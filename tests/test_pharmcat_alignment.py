"""PharmCAT reference evidence and manifest details."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.prepared_data import cacheable_tool
from tests.test_pharmcat import (
    REF_SEQS,
    SNPS,
    _base,
    _release,
    _vcf,
    _view,
)
from tests.test_pharmcat import (
    pharmcat_env as pharmcat_env,
)
from tests.test_pharmcat_resources import update_positions
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.reference_evidence import DEPTH_ONLY, ROLE, Provenance
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.main import main

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_POSITIONS_CACHE: dict[str | None, tuple[bytes, bytes]] = {}
_BAM_ALIGNMENT_CACHE: dict[tuple[str, str | None], tuple[bytes, bytes]] = {}
_SESSION_FIXTURE_CACHE: Path | None = None


def _resolve_cacheable_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved_tool(
    exe: str, expected: Path | None, env: Mapping[str, str] | None = None
) -> bool:
    if expected is None:
        return False
    path_env = env.get("PATH") if isinstance(env, Mapping) else None
    candidate = (
        shutil.which(exe, path=path_env)
        if os.sep not in exe and "/" not in exe
        else exe
    )
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == expected
    except OSError:
        return False


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if not isinstance(proc, _CompletedProcess)
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)


def _faidx_line_width(fasta_path: str, chrom: str) -> int:
    fai = Path(f"{fasta_path}.fai")
    try:
        for line in fai.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 4 and parts[0] == chrom:
                width = int(parts[3])
                return width if width > 0 else 60
    except (OSError, ValueError):
        pass
    return 60


def _run_local_pysam_query(
    cmd: list[str],
    *,
    bcftools_path: Path | None,
    samtools_path: Path | None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    exe = cmd[0]
    args = cmd[1:]
    if _matches_resolved_tool(exe, bcftools_path, env):
        # bcftools view -H <vcf>
        if len(args) == 3 and args[0] == "view" and args[1] == "-H":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, "".join(str(rec) for rec in vf), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        # bcftools view <vcf> (plain read-only dump)
        if len(args) == 2 and args[0] == "view" and not args[1].startswith("-"):
            target = args[1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header) + "".join(str(rec) for rec in vf), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_resolved_tool(exe, samtools_path, env):
        # samtools view -H <bam|cram>
        if len(args) == 3 and args[0] == "view" and args[1] == "-H":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, check_sq=False) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        # samtools faidx <fasta> <chrom:start-end>
        if (
            len(args) == 3
            and args[0] == "faidx"
            and not args[1].startswith("-")
            and ":" in args[2]
            and "-" in args[2]
        ):
            target, region = args[1], args[2]
            if not Path(target).is_file() or not Path(f"{target}.fai").is_file():
                return None
            chrom = region.split(":", 1)[0]
            width = _faidx_line_width(target, chrom)
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.FastaFile(target) as ff:
                        seq = ff.fetch(region=region)
                except (OSError, ValueError, KeyError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
            wrapped = "\n".join(seq[i : i + width] for i in range(0, len(seq), width))
            out = f">{region}\n{wrapped}\n" if wrapped else f">{region}\n"
            return (0, out, "")
    return None


def _mpileup_cache_key(args: list[str], bcftools_path: Path) -> str | None:
    """Content-addressed key for read-only ``bcftools mpileup ... -Ov <bam>``."""
    if (
        _pysam is None
        or len(args) < 6
        or args[0] != "mpileup"
        or "-Ov" not in args
        or "-o" in args
        or "--output" in args
    ):
        return None
    ref_path: str | None = None
    bed_path: str | None = None
    bam_path = args[-1]
    if bam_path.startswith("-") or not Path(bam_path).is_file():
        return None
    norm_flags: list[str] = []
    i = 1
    while i < len(args) - 1:
        token = args[i]
        if token == "-f" and i + 1 < len(args) - 1:
            ref_path = args[i + 1]
            norm_flags.extend(("-f", "<REF>"))
            i += 2
        elif token == "-T" and i + 1 < len(args) - 1:
            bed_path = args[i + 1]
            norm_flags.extend(("-T", "<BED>"))
            i += 2
        else:
            norm_flags.append(token)
            i += 1
    if not ref_path or not bed_path:
        return None
    if not Path(ref_path).is_file() or not Path(bed_path).is_file():
        return None
    try:
        bed_bytes = Path(bed_path).read_bytes()
        stat = bcftools_path.stat()
    except OSError:
        return None
    contigs = sorted(
        {
            line.split("\t", 1)[0]
            for line in bed_bytes.decode("utf-8").splitlines()
            if line and not line.startswith("#")
        }
    )
    hasher = hashlib.sha256()
    hasher.update(f"{bcftools_path}\0{stat.st_mtime_ns}\0{stat.st_size}\0".encode())
    hasher.update("\0".join(norm_flags).encode("utf-8"))
    hasher.update(b"\0BED\0")
    hasher.update(bed_bytes)
    with _PYSAM_LOCK:
        prev = _pysam.set_verbosity(0)
        try:
            with _pysam.FastaFile(ref_path) as ff:
                for chrom in contigs:
                    hasher.update(b"\0SEQ\0")
                    hasher.update(chrom.encode("utf-8"))
                    hasher.update(b"\0")
                    if chrom in ff.references:
                        hasher.update(ff.fetch(chrom).encode("ascii"))
            with _pysam.AlignmentFile(bam_path, "rb") as af:
                contig_set = set(contigs)
                sq_entries = [
                    (sq["SN"], sq["LN"])
                    for sq in af.header.to_dict().get("SQ", ())
                    if sq.get("SN") in contig_set
                ]
                hasher.update(b"\0SQ\0")
                hasher.update(json.dumps(sq_entries).encode("utf-8"))
                ignore_rg = "--ignore-RG" in norm_flags
                if not ignore_rg:
                    hasher.update(b"\0RG\0")
                    hasher.update(
                        json.dumps(af.header.to_dict().get("RG", ())).encode("utf-8")
                    )
                hasher.update(b"\0REC\0")
                for read in af.fetch(until_eof=True):
                    fields = read.to_string().split("\t")
                    tags = [
                        tag
                        for tag in fields[11:]
                        if not tag.startswith(("MD:", "NM:"))
                        and (not ignore_rg or not tag.startswith("RG:"))
                    ]
                    hasher.update("\t".join((*fields[:11], *tags)).encode("utf-8"))
                    hasher.update(b"\n")
        except (OSError, ValueError, KeyError):
            return None
        finally:
            _pysam.set_verbosity(prev)
    return hasher.hexdigest()


def _read_mpileup_cache(cache_dir: Path, digest: str) -> tuple[str, str] | None:
    path = cache_dir / f"{digest}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("stdout"), str)
        and isinstance(payload.get("stderr"), str)
    ):
        return payload["stdout"], payload["stderr"]
    return None


def _write_mpileup_cache(
    cache_dir: Path, digest: str, stdout_text: str, stderr_text: str
) -> None:
    target = cache_dir / f"{digest}.json"
    if target.is_file():
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(target) + ".lock"):
        if target.is_file():
            return
        tmp = target.with_name(f".{digest}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(
                json.dumps({"stdout": stdout_text, "stderr": stderr_text}),
                encoding="utf-8",
            )
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)


def _install_local_htslib_accel(
    monkeypatch: pytest.MonkeyPatch, mpileup_cache_dir: Path
) -> None:
    if _pysam is None:
        return
    bcftools_path = _resolve_cacheable_tool("bcftools")
    samtools_path = _resolve_cacheable_tool("samtools")
    if bcftools_path is None and samtools_path is None:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        env = kwargs.get("env")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        env_map = env if isinstance(env, Mapping) else None
        if same_cwd and compatible_stdin:
            result = _run_local_pysam_query(
                cmd_list,
                bcftools_path=bcftools_path,
                samtools_path=samtools_path,
                env=env_map,
            )
            if result is not None:
                code, stdout_text, stderr_text = result
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target,
                    stdout_text,
                    text=text,
                    fallback_stream=None,
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target,
                    stderr_text,
                    text=text,
                    fallback_stream=None,
                )
                return _CompletedProcess(
                    cmd_list,
                    code,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
            if (
                bcftools_path is not None
                and kwargs.get("stdout") == subprocess.PIPE
                and kwargs.get("stderr") in (None, subprocess.PIPE, subprocess.DEVNULL)
                and _matches_resolved_tool(cmd_list[0], bcftools_path, env_map)
            ):
                digest = _mpileup_cache_key(cmd_list[1:], bcftools_path)
                if digest is not None:
                    cached = _read_mpileup_cache(mpileup_cache_dir, digest)
                    if cached is not None:
                        stdout_text, stderr_text = cached
                        text = bool(kwargs.get("text") or kwargs.get("encoding"))
                        out_stream, out_data = _deliver_stream(
                            kwargs.get("stdout"),
                            stdout_text,
                            text=text,
                            fallback_stream=None,
                        )
                        err_stream, err_data = _deliver_stream(
                            kwargs.get("stderr"),
                            stderr_text,
                            text=text,
                            fallback_stream=None,
                        )
                        return _CompletedProcess(
                            cmd_list,
                            0,
                            out_stream,
                            err_stream,
                            stdout_data=out_data,
                            stderr_data=err_data,
                        )
                    proc = prev_spawn(self, name, cmd, factory=factory, **kwargs)
                    orig_communicate = proc.communicate

                    def _caching_communicate(*c_args: Any, **c_kwargs: Any) -> Any:
                        out, err = orig_communicate(*c_args, **c_kwargs)
                        if proc.returncode == 0 and out is not None:
                            out_str = (
                                out
                                if isinstance(out, str)
                                else out.decode("utf-8", errors="replace")
                            )
                            err_str = (
                                ""
                                if err is None
                                else err
                                if isinstance(err, str)
                                else err.decode("utf-8", errors="replace")
                            )
                            _write_mpileup_cache(
                                mpileup_cache_dir, digest, out_str, err_str
                            )
                        return out, err

                    proc.communicate = _caching_communicate  # type: ignore[method-assign]
                    return proc
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def _fast_caller_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    monkeypatch.setattr(
        sys.modules[__name__],
        "_SESSION_FIXTURE_CACHE",
        shared_basetemp_cache(tmp_path_factory, "pharmcat-alignment-fixtures"),
    )
    _install_safe_terminate(monkeypatch)
    install_in_process_caller_fakes(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    _install_local_htslib_accel(
        monkeypatch,
        shared_basetemp_cache(tmp_path_factory, "pharmcat-alignment-mpileup"),
    )


@cache
def _cli_parser() -> tuple[Any, Any]:
    return build_parser(lazy=True)


def run_wgsextract(*argv: str) -> None:
    args, _ = parse_args(*_cli_parser(), list(argv))
    args.func(args)


def _cached_files(
    cache_dir: Path | None,
    key_bytes: bytes,
    names: tuple[str, ...],
    build: Any,
    destinations: tuple[Path, ...],
) -> None:
    if cache_dir is None:
        build(destinations)
        return
    digest = hashlib.sha256(key_bytes).hexdigest()
    entry = cache_dir / digest
    complete = entry / "complete"
    if not (complete.is_file() and all((entry / n).is_file() for n in names)):
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not (complete.is_file() and all((entry / n).is_file() for n in names)):
                staging = cache_dir / f".{digest}.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    build(tuple(staging / n for n in names))
                    (staging / "complete").touch()
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
    for name, dest in zip(names, destinations, strict=True):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry / name, dest)


@pytest.fixture
def inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    release = _release(tmp_path / "pharmcat")
    bgzip = get_tool_path("bgzip")
    cached_pos = _POSITIONS_CACHE.get(bgzip)
    if cached_pos is None:
        base_positions = (release / "pharmcat_positions.vcf").read_bytes()

        def _build_positions(dests: tuple[Path, Path]) -> None:
            stage = dests[0].parent
            dests[0].write_bytes(base_positions)
            targets = [
                (p, _base(p))
                for p in (110, 125, 130, 135, 140, 145, 155, 160, 175, 185, 195, 199)
            ] + [(165, _base(165) + _base(166))]
            update_positions(
                stage,
                "".join(
                    f"chr1\t{pos}\t.\t{ref}\t{'A' if ref == 'T' else 'T'}\t.\t.\t.\n"
                    for pos, ref in targets
                ),
            )

        _cached_files(
            _SESSION_FIXTURE_CACHE,
            b"positions\0" + (bgzip or "").encode("utf-8") + b"\0" + base_positions,
            ("pharmcat_positions.vcf", "pharmcat_positions.vcf.bgz"),
            _build_positions,
            (
                release / "pharmcat_positions.vcf",
                release / "pharmcat_positions.vcf.bgz",
            ),
        )
        _POSITIONS_CACHE[bgzip] = (
            (release / "pharmcat_positions.vcf").read_bytes(),
            (release / "pharmcat_positions.vcf.bgz").read_bytes(),
        )
    else:
        (release / "pharmcat_positions.vcf").write_bytes(cached_pos[0])
        (release / "pharmcat_positions.vcf.bgz").write_bytes(cached_pos[1])
    vcf = Path(
        _vcf(
            tmp_path / "sample.vcf.gz",
            f"{{c}}\t155\t.\t{_base(155)}\tT\t.\tPASS\t.\tGT\t./.\n"
            f"{{c}}\t190\t.\t{_base(190)}\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    return release, vcf, write_fasta(tmp_path / "genome.fa", {"chr1": REF_SEQS["chr1"]})


def _alignment(
    path: Path,
    *,
    sample: str = "HG002",
    contig: str = "chr1",
    chr1_length: int = 400,
    reference: Path | None = None,
    extra_contigs: tuple[tuple[str, int], ...] = (),
) -> Path:
    sam = path.with_suffix(".sam")
    with sam.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(
            f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:{contig}\tLN:{chr1_length}\n"
        )
        for name, length in extra_contigs:
            stream.write(f"@SQ\tSN:{name}\tLN:{length}\n")
        if sample:
            stream.write(f"@RG\tID:one\tSM:{sample}\n")
        rg = "\tRG:Z:one" if sample else ""
        for pos, count, alt_count, mapq, quality in (
            (110, 12, 0, 60, "I"),
            (125, 4, 0, 60, "I"),
            (130, 12, 0, 255, "I"),
            (135, 12, 0, 60, "*"),
            (140, 12, 0, 60, "I"),
            (145, 12, 1, 60, "I"),
            (155, 12, 0, 60, "I"),
            (160, 12, 0, 60, "I"),
            (165, 12, 0, 60, "I"),
            (175, 12, 0, 60, "+"),
            (185, 12, 0, 10, "I"),
        ):
            for i in range(count):
                base = _base(pos) if i >= alt_count else "C"
                stream.write(
                    f"r{pos}_{i}\t0\t{contig}\t{pos}\t{mapq}\t1M\t*\t0\t0\t"
                    f"{base}\t{quality}{rg if pos != 140 else ''}\n"
                )
            if pos == 155:
                # The deletion's anchor is outside the definition at 160.
                seq = REF_SEQS["chr1"][156:159] + REF_SEQS["chr1"][162:164]
                for i in range(12):
                    stream.write(
                        f"del{i}\t0\t{contig}\t157\t60\t3M3D2M\t*\t0\t0\t"
                        f"{seq}\t{'I' * len(seq)}{rg}\n"
                    )
        # A supported insertion anchored at 199 must not become a reference call.
        start = 198
        bases = REF_SEQS["chr1"][start - 1 : start + 8]
        for i in range(12):
            seq = f"{bases[:2]}A{bases[2:]}" if i < 6 else bases
            cigar = "2M1I7M" if i < 6 else "9M"
            stream.write(
                f"indel{i}\t0\t{contig}\t{start}\t60\t{cigar}\t*\t0\t0\t"
                f"{seq}\t{'I' * len(seq)}{rg}\n"
            )
    samtools = get_tool_path("samtools")
    sam_text = sam.read_text(encoding="utf-8")
    if reference is None:
        key = (sam_text, samtools)
        cached_bam = _BAM_ALIGNMENT_CACHE.get(key)
        if cached_bam is not None:
            path.write_bytes(cached_bam[0])
            Path(f"{path}.bai").write_bytes(cached_bam[1])
            return path

        def _build_bam(dests: tuple[Path, Path]) -> None:
            run_command(["samtools", "view", "-b", "-o", str(dests[0]), str(sam)])
            run_command(["samtools", "index", str(dests[0])])

        _cached_files(
            _SESSION_FIXTURE_CACHE,
            f"bam\0{samtools or ''}\0{sam_text}".encode(),
            ("reads.bam", "reads.bam.bai"),
            _build_bam,
            (path, Path(f"{path}.bai")),
        )
        _BAM_ALIGNMENT_CACHE[key] = (
            path.read_bytes(),
            Path(f"{path}.bai").read_bytes(),
        )
        return path
    ref_bytes = reference.read_bytes()

    def _build_cram(dests: tuple[Path, Path]) -> None:
        # Encode against an ephemeral copy inside staging so the CRAM's UR
        # never points to another test's live FASTA after staging is cleaned.
        stage_ref = dests[0].parent / "encode_ref.fa"
        shutil.copy2(reference, stage_ref)
        shutil.copy2(f"{reference}.fai", f"{stage_ref}.fai")
        try:
            run_command(
                [
                    "samtools",
                    "view",
                    "-C",
                    "-T",
                    str(stage_ref),
                    "-o",
                    str(dests[0]),
                    str(sam),
                ]
            )
            run_command(["samtools", "index", str(dests[0])])
        finally:
            stage_ref.unlink(missing_ok=True)
            Path(f"{stage_ref}.fai").unlink(missing_ok=True)

    _cached_files(
        _SESSION_FIXTURE_CACHE,
        b"cram\0"
        + (samtools or "").encode("utf-8")
        + b"\0"
        + sam_text.encode("utf-8")
        + b"\0"
        + ref_bytes,
        ("reads.cram", "reads.cram.crai"),
        _build_cram,
        (path, Path(f"{path}.crai")),
    )
    return path


@pytest.mark.parametrize("kind", ["bam", "cram", "cram-auto", "cram-library-fasta"])
def test_1477_alignment_only_fills_absent_and_covered_ref_only_sites(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None, kind: str
) -> None:
    release, vcf, ref = inputs
    library = tmp_path / "library"
    auto = kind in {"cram-auto", "cram-library-fasta"}
    extra = (("decoy", 10), ("DECOY", 20)) if auto else ()
    sequences = {"1": REF_SEQS["chr1"], **{n: "A" * k for n, k in extra}}
    cram_ref = write_fasta(ref, sequences) if kind != "bam" else None
    aln = _alignment(
        tmp_path / ("reads.cram" if cram_ref is not None else "reads.bam"),
        reference=cram_ref,
        contig="1" if cram_ref is not None else "chr1",
        extra_contigs=extra,
    )
    if auto:
        (library / "genomes").mkdir(parents=True)
        write_fasta(library / "genomes" / "decoy.fa", {"chr1": REF_SEQS["chr1"]})
        # A FASTA may list contigs in a different order than the CRAM header.
        original = write_fasta(
            tmp_path / "reordered.fa", dict(reversed(sequences.items()))
        )
        moved = (
            library / "genomes" if kind == "cram-auto" else tmp_path
        ) / "original.fa.bgz"

        def _build_bgz_fasta(dests: tuple[Path, Path, Path]) -> None:
            with dests[0].open("wb") as stream:
                run_command(["bgzip", "-c", str(original)], stdout=stream)
            run_command(["samtools", "faidx", str(dests[0])])

        _cached_files(
            _SESSION_FIXTURE_CACHE,
            b"bgz-fasta\0"
            + (get_tool_path("bgzip") or "").encode("utf-8")
            + b"\0"
            + (get_tool_path("samtools") or "").encode("utf-8")
            + b"\0"
            + original.read_bytes(),
            ("original.fa.bgz", "original.fa.bgz.fai", "original.fa.bgz.gzi"),
            _build_bgz_fasta,
            (moved, Path(f"{moved}.fai"), Path(f"{moved}.gzi")),
        )
        incomplete = moved.with_name("incomplete.fa.bgz")
        shutil.copyfile(moved, incomplete)
        shutil.copyfile(f"{moved}.fai", f"{incomplete}.fai")
        ref.unlink()
    else:
        moved = ref.with_name("moved.fa")
        if cram_ref is not None:
            # A decoder must use the supplied FASTA, not the CRAM's original UR.
            ref.rename(moved)
            Path(f"{ref}.fai").rename(Path(f"{moved}.fai"))
    out = tmp_path / "out"
    argv = ["health", "pgx", "--vcf-input", str(vcf), "--pharmcat-dir",
            str(release), "--alignment", str(aln), "--outdir", str(out),
            "--confidence-depth", "8", "20"]  # fmt: skip
    if auto:
        config = get_config_path()
        with config.open("a", encoding="utf-8") as settings:
            settings.write(f"reference_library = {json.dumps(str(library))}\n")
    if kind == "cram-library-fasta":
        argv.extend(("--ref", str(moved)))
    elif not auto:
        argv.extend(("--alignment-reference", str(moved if cram_ref else ref)))
    main(argv)
    rows = (r.split("\t") for r in _view(release / "seen.vcf.gz", "-H"))
    assert {int(row[1]): row[9] for row in rows} == {
        110: "0/0",
        125: "./.",
        130: "./.",
        135: "./.",
        140: "./.",
        145: "./.",
        155: "./.",
        160: "./.",
        165: "./.",
        175: "./.",
        185: "./.",
        190: "0/1",
        195: "./.",
        199: "./.",
    }
    report = json.loads(
        (out / "sample.reference-evidence.json").read_text(encoding="utf-8")
    )
    assert report["source"] == "alignment"
    assert report["made_reference"] == 1
    assert report["left_missing"] == 11
    assert report["thresholds"]["min_depth"] == 8
    assert {row["pos"] for row in report["missing_positions"]} == {
        125,
        130,
        135,
        140,
        145,
        160,
        165,
        175,
        185,
        195,
        199,
    }
    manifest_path = next(out.glob("manifests/*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    summary = manifest["details"]["pharmcat_reference_evidence"]
    assert summary == {
        key: value for key, value in report.items() if key != "missing_positions"
    }
    assert any(item["path"] == str(aln) for item in manifest["inputs"])
    assert next(
        item["path"]
        for item in manifest["inputs"]
        if item["role"] == "alignment_reference"
    ) == str(moved if cram_ref else ref)


@pytest.mark.parametrize(
    ("matching", "problem"),
    [(False, "No indexed FASTA matches"), (True, "Multiple indexed FASTAs match")],
)
def test_1885_alignment_reference_lookup_rejects_non_unique_matches(
    tmp_path: Path,
    inputs: tuple[Path, Path, Path],
    pharmcat_env: None,
    matching: bool,
    problem: str,
) -> None:
    release, vcf, ref = inputs
    aln = _alignment(tmp_path / "reads.cram", reference=ref)
    library = tmp_path / "library"
    library.mkdir()
    sequence = REF_SEQS["chr1"] if matching else REF_SEQS["chr1"] + "N"
    for name in ("first.fa", "second.fa"):
        write_fasta(library / name, {"chr1": sequence})
    args = [
        "health", "pgx", "--vcf-input", str(vcf), "--pharmcat-dir", str(release),
        "--alignment", str(aln), "--ref", str(library),
    ]  # fmt: skip
    with pytest.raises(WGSExtractError, match=f"{problem}.*--alignment-reference"):
        run_wgsextract(*args)
    assert not (release / "seen.vcf.gz").exists()
    if matching:
        run_wgsextract(*args, "--alignment-reference", str(ref))
        assert (release / "seen.vcf.gz").is_file()


def test_1885_manifest_preserves_reported_activity_scores(
    tmp_path: Path, pharmcat_env: None
) -> None:
    release = _release(tmp_path / "pharmcat")
    shutil.copyfile(
        Path(__file__).parent / "fixtures" / "pharmcat_activity_scores.phenotype.json",
        release / "recorded.phenotype.json",
    )
    (release / "pharmcat_pipeline").write_text(
        "import shutil, sys\n"
        "from pathlib import Path\n"
        "out = Path(sys.argv[sys.argv.index('-o') + 1])\n"
        "stem = sys.argv[sys.argv.index('-bf') + 1]\n"
        "shutil.copyfile(Path(__file__).with_name('recorded.phenotype.json'), "
        "out / f'{stem}.phenotype.json')\n",
        encoding="utf-8",
    )
    vcf = _vcf(tmp_path / "sample.vcf.gz", SNPS)
    out = tmp_path / "out"
    main(["health", "pgx", "--vcf-input", vcf, "--pharmcat-dir", str(release),
          "--outdir", str(out)])  # fmt: skip
    manifest_path = next(out.glob("manifests/*.manifest.json"))
    genes = json.loads(manifest_path.read_text(encoding="utf-8"))["details"][
        "pharmcat_genes"
    ]
    assert {
        row["gene"]: (
            [call["activity_score"] for call in row["alternatives"]],
            row["activity_score_consistent"],
            row["activity_score"],
        )
        for row in genes
    } == {
        "CYP2C9": (["0.0"], True, "0.0"),
        "CYP2C19": ([None], False, None),
        "CYP2D6": (["≥3.0", "≥3.0"], True, "≥3.0"),
        "DPYD": (["1.0", "1.5"], False, None),
        "TPMT": (["No Result"], False, None),
    }


@pytest.mark.parametrize(
    ("sample", "length", "problem"),
    [("other", 400, "sample mismatch"), ("HG002", 401, "length")],
)
def test_1477_refuses_incompatible_alignment(
    tmp_path: Path,
    inputs: tuple[Path, Path, Path],
    pharmcat_env: None,
    sample: str,
    length: int,
    problem: str,
) -> None:
    release, vcf, ref = inputs
    aln = _alignment(tmp_path / "reads.bam", sample=sample, chr1_length=length)
    with pytest.raises(WGSExtractError, match=problem):
        run_wgsextract(
            "health", "pgx", "--vcf-input", str(vcf),
            "--pharmcat-dir", str(release), "--alignment", str(aln),
            "--alignment-reference", str(ref),
        )  # fmt: skip
    assert not (release / "seen.vcf.gz").exists()


def test_1477_refuses_vcf_assembly_without_contig_lengths(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None
) -> None:
    release, _, _ = inputs
    vcf = tmp_path / "grch37.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,assembly=GRCh37>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n",
        encoding="utf-8",
        newline="\n",
    )
    aln = _alignment(tmp_path / "reads.bam")
    with pytest.raises(WGSExtractError, match="GRCh38 VCF"):
        run_wgsextract(
            "health", "pgx", "--vcf-input", str(vcf),
            "--pharmcat-dir", str(release), "--alignment", str(aln),
        )  # fmt: skip


def test_1477_pileup_limit_applies_before_base_quality(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None
) -> None:
    release, vcf, fasta = inputs
    reads = tmp_path / "capped.bam"
    sam = reads.with_suffix(".sam")
    ref = _base(110)
    with sam.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(
            "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:400\n@RG\tID:one\tSM:HG002\n"
        )
        values = [(ref, "I")] * 12 + [(ref, "+")] * 10_000 + [("A", "I")] * 12
        for i, (base, quality) in enumerate(values):
            stream.write(
                f"r{i}\t0\tchr1\t110\t60\t1M\t*\t0\t0\t{base}\t{quality}\tRG:Z:one\n"
            )
    run_command(["samtools", "view", "-b", "-o", str(reads), str(sam)])
    run_command(["samtools", "index", str(reads)])
    main(["health", "pgx", "--vcf-input", str(vcf), "--pharmcat-dir",
          str(release),           "--alignment", str(reads), "--alignment-reference", str(fasta),
          "--outdir", str(tmp_path / "out")])  # fmt: skip
    rows = (r.split("\t") for r in _view(release / "seen.vcf.gz", "-H"))
    assert next(row[9] for row in rows if row[1] == "110") == "./."


def test_1477_explicit_alignment_overrides_companion_but_not_no_calls(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None
) -> None:
    release, vcf, ref = inputs
    gvcf = _vcf(
        tmp_path / "companion.g.vcf.gz",
        "{c}\t101\t.\tA\t<*>\t.\tPASS\tEND=200;MIN_DP=30\tGT:DP\t0/0:30\n",
        header=Provenance("bcftools", "1.24", DEPTH_ONLY).header()
        + '\n##INFO=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Read depth">\n',
    )
    producer = CommandResult(command="call all")
    producer.add_output(vcf, "variants")
    producer.add_output(gvcf, ROLE)
    producer.set_manifest_stem(tmp_path / "producer")
    producer.finalize(probe_tools=False)
    producer.write_manifest()
    params = api.HealthPgxParams(vcf_input=vcf, pharmcat_dir=release)
    companion = api.health.pgx(params)
    assert companion.details is not None
    summary = companion.details["pharmcat_reference_evidence"]
    assert isinstance(summary, dict) and summary["source"] == "companion_gvcf"
    aln = _alignment(tmp_path / "reads.bam", sample="")
    aligned = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf, pharmcat_dir=release, alignment=aln, alignment_reference=ref
        )
    )
    assert all(item.role != ROLE for item in aligned.inputs)
    assert any(w.code == "alignment_sample_unverified" for w in aligned.warnings)
    rows = {
        r.split("\t")[1]: r.split("\t")[9] for r in _view(release / "seen.vcf.gz", "-H")
    }
    assert rows["125"] == "./." and rows["155"] == "./."
    with pytest.raises(UsageError, match="cannot be used together"):
        api.HealthPgxParams(vcf_input=vcf, alignment=aln, absent_to_ref=True)


@pytest.mark.parametrize("alignment_kind", ["bam", "cram", "unknown", "none"])
def test_1967_joint_pgx_confidence_uses_only_the_matched_alignment_freemix(
    tmp_path: Path,
    inputs: tuple[Path, Path, Path],
    pharmcat_env: None,
    alignment_kind: str,
) -> None:
    release, _, reference = inputs
    (tmp_path / "genome-config.toml").touch()
    joint = tmp_path / "family.vcf"
    joint.write_text(
        "##fileformat=VCFv4.2\n##reference=GRCh38\n##contig=<ID=chr1,length=400>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tOTHER\tHG002\n"
        f"chr1\t150\t.\t{_base(150)}\tT\t50\tPASS\t.\tGT:DP:GQ:AD\t0/0:40:90:40,0\t0/1:40:90:20,20\n",
        encoding="utf-8",
    )
    workspace = SampleWorkspace(tmp_path)
    other = _alignment(tmp_path / "other.bam", sample="OTHER")
    workspace.record(
        "contamination", other, 0.4, method="VerifyBamID2", confidence="high"
    )
    alignment = None
    if alignment_kind != "none":
        cram = alignment_kind == "cram"
        alignment = _alignment(
            tmp_path / ("selected.cram" if cram else "selected.bam"),
            sample="" if alignment_kind == "unknown" else "HG002",
            reference=reference if cram else None,
        )
        workspace.record(
            "contamination", alignment, 0.2, method="VerifyBamID2", confidence="high"
        )

    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=joint,
            sample="HG002",
            pharmcat_dir=release,
            alignment=alignment,
            alignment_reference=reference if alignment is not None else None,
        )
    )
    contaminated = alignment_kind in {"bam", "cram"}
    assert [
        warning.details["freemix"]
        for warning in result.warnings
        if warning.code == "sample_contamination"
    ] == ([0.2] if contaminated else [])
    assert result.details is not None
    (summary,) = [
        row for row in result.details["confidence"] if row["role"] == "pgx_calls"
    ]
    (finding,) = [row for row in summary["findings"] if row["pos"] == 150]
    assert finding["confidence"] == ("moderate" if contaminated else "high")
