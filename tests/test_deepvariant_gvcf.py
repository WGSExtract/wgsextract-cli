"""Focused deepvariant gvcf regressions."""

import gzip
import io
import os
import random
import shutil
import struct
import subprocess
import sys
import threading
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.disk_volumes import GIB
from tests.fakes.in_process_callers import _CompletedProcess
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import (
    sam_to_bam,
    soft_mask_reference,
    vcf_body,
    vcf_calls,
    write_fasta,
)
from tests.test_caller_ploidy import sex_par as sex_par
from tests.test_deepvariant import (
    STAGES,
    call,
    call_with_evidence,
    evidence_state,
    rerun,
    visible,
)
from tests.test_deepvariant import (
    apple as apple,
)
from tests.test_deepvariant import (
    arm64 as arm64,
)
from tests.test_deepvariant import (
    big_cram as big_cram,
)
from tests.test_deepvariant import (
    dv as dv,
)
from tests.test_deepvariant import (
    genome_fai as genome_fai,
)
from tests.test_deepvariant import (
    linux_native as linux_native,
)
from tests.test_deepvariant import (
    linux_x86 as linux_x86,
)
from tests.test_deepvariant import (
    mac_native as mac_native,
)
from tests.test_deepvariant import (
    rosetta as rosetta,
)
from tests.test_deepvariant import (
    ultima_gpu as ultima_gpu,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli.commands.vcf import deepvariant
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.reference_evidence import (
    INDEX_ROLE,
    ROLE,
    State,
    parse_provenance,
)
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()
_DECOYS = tuple(f"decoy_{i:04d}_" + "alt_" * 20 for i in range(3300))
_BGZF_MAX_BLOCK = 65_280
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
    b"\x1b\x00\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)
_REAL_BCFTOOLS = (
    Path(p).resolve() if (p := shutil.which("bcftools")) is not None else None
)
_REAL_BGZIP = Path(p).resolve() if (p := shutil.which("bgzip")) is not None else None
_REAL_SAMTOOLS = (
    Path(p).resolve() if (p := shutil.which("samtools")) is not None else None
)


def _bgzf_block(chunk: bytes) -> bytes:
    comp = zlib.compressobj(level=1, method=zlib.DEFLATED, wbits=-15)
    compressed = comp.compress(chunk) + comp.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(chunk) & 0xFFFFFFFF, len(chunk))
    return header + compressed + trailer


class _PipeThreadProcess:
    """Minimal Popen-compatible pipe producer for in-process reheader/bgzip."""

    def __init__(self, args: list[str], target: Any) -> None:
        self.args = args
        self.pid = 0
        self.returncode: int | None = None
        self.stdin: Any = None
        r_fd, w_fd = os.pipe()
        self.stdout = os.fdopen(r_fd, "rb")
        self.stderr = None
        self._w_fd = w_fd
        self._thread = threading.Thread(
            target=self._run, args=(target, w_fd), daemon=True
        )
        self._thread.start()

    def _run(self, target: Any, w_fd: int) -> None:
        try:
            with os.fdopen(w_fd, "wb") as sink:
                target(sink)
            self.returncode = 0
        except BrokenPipeError:
            self.returncode = 0
        except Exception:
            self.returncode = 1

    def poll(self) -> int | None:
        return self.returncode

    def _internal_poll(self, *_args: Any, **_kwargs: Any) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
        return 0 if self.returncode is None else self.returncode

    def communicate(
        self, input: Any = None, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        del input
        data = self.stdout.read()
        self.stdout.close()
        self.wait(timeout=timeout)
        return data, b""

    def terminate(self) -> None:
        with suppress(OSError):
            self.stdout.close()

    def kill(self) -> None:
        self.terminate()


def _resolve_path_env(env: object) -> tuple[bool, str | None]:
    if env is None:
        return True, None
    if not isinstance(env, Mapping):
        return False, None
    path_val = env.get("PATH")
    if "PATH" not in env or not isinstance(path_val, str):
        return False, None
    return True, path_val


def _resolved_matches(exe: object, expected: Path | None, path_env: str | None) -> bool:
    if expected is None or not isinstance(exe, str) or "\x00" in exe:
        return False
    located = shutil.which(exe, path=path_env)
    if not located:
        return False
    try:
        return Path(located).resolve() == expected
    except OSError:
        return False


@contextmanager
def _guard_terminate_trees(fake_types: tuple[type, ...]) -> Iterator[None]:
    """Handle synthetic in-process handles across all wgsextract_cli.* aliases."""
    orig = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real: list[Any] = []
        for proc in processes:
            if isinstance(proc, fake_types):
                if hasattr(proc, "terminate"):
                    proc.terminate()
            else:
                real.append(proc)
        if real:
            orig(real)

    def _project_modules() -> list[Any]:
        return [
            mod
            for name, mod in list(sys.modules.items())
            if mod is not None
            and (name == "wgsextract_cli" or name.startswith("wgsextract_cli."))
        ]

    for mod in _project_modules():
        if getattr(mod, "terminate_trees", None) is orig:
            mod.terminate_trees = _safe_terminate
    try:
        yield
    finally:
        for mod in _project_modules():
            if getattr(mod, "terminate_trees", None) is _safe_terminate:
                mod.terminate_trees = orig


def _read_vcf_header_lines(vcf_path: str) -> str:
    lines: list[str] = []
    with gzip.open(vcf_path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("#"):
                lines.append(line)
            else:
                break
    return "".join(lines)


def _query_vcf_regions_tsv(regions_tsv: str, vcf_path: str) -> str | None:
    if _pysam is None or not Path(f"{vcf_path}.tbi").is_file():
        return None
    intervals: list[tuple[str, int, int]] = []
    try:
        for raw in Path(regions_tsv).read_text(encoding="utf-8").splitlines():
            if not raw or raw.startswith("#"):
                continue
            parts = raw.split("\t")
            if len(parts) < 3:
                return None
            chrom, start, end = parts[0], int(parts[1]), int(parts[2])
            if start < 1 or end < start:
                return None
            intervals.append((chrom, start, end))
    except (OSError, ValueError):
        return None
    # Verify non-overlapping per contig so TabixFile fetch preserves exact order.
    seen_contigs: dict[str, int] = {}
    for chrom, start, end in intervals:
        prev_end = seen_contigs.get(chrom)
        if prev_end is not None and start <= prev_end:
            return None
        seen_contigs[chrom] = end
    out: list[str] = []
    seen_records: set[str] = set()
    try:
        with _pysam.TabixFile(vcf_path) as tb:
            contigs = set(tb.contigs)
            for chrom, start, end in intervals:
                if chrom not in contigs:
                    continue
                for rec in tb.fetch(chrom, start - 1, end):
                    if rec not in seen_records:
                        seen_records.add(rec)
                        out.append(rec + "\n")
    except (OSError, ValueError):
        return None
    return "".join(out)


def _samtools_idxstats_text(bam_path: str) -> str | None:
    if _pysam is None or not Path(bam_path).is_file():
        return None
    if not (Path(f"{bam_path}.bai").is_file() or Path(f"{bam_path}.csi").is_file()):
        return None
    try:
        with _pysam.AlignmentFile(bam_path, "rb") as aln:
            lines = [
                f"{stat.contig}\t{aln.get_reference_length(stat.contig)}\t{stat.mapped}\t{stat.unmapped}\n"
                for stat in aln.get_index_statistics()
            ]
            lines.append(f"*\t0\t0\t{aln.nocoordinate}\n")
            return "".join(lines)
    except (OSError, ValueError):
        return None


def _completed_output(
    cmd: list[str], out_str: str, kwargs: Mapping[str, Any]
) -> _CompletedProcess:
    text = bool(kwargs.get("text") or kwargs.get("encoding"))
    payload: str | bytes = out_str if text else out_str.encode("utf-8")
    empty: str | bytes = "" if text else b""
    return _CompletedProcess(cmd, 0, None, None, stdout_data=payload, stderr_data=empty)


@pytest.fixture(autouse=True)
def _fast_gvcf_tools(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Serve verified read-only gVCF queries and reheader/bgzip-dc pipe stages
    in-process while keeping real subprocesses for everything else."""
    if _pysam is None:
        yield
        return
    orig_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[object],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        env_ok, path_env = _resolve_path_env(kwargs.get("env"))
        if (
            factory is None
            and env_ok
            and isinstance(cmd, Sequence)
            and not isinstance(cmd, (str, bytes))
            and cmd
            and isinstance(cmd[0], str)
            and "\x00" not in cmd[0]
        ):
            cwd = kwargs.get("cwd")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            if same_cwd:
                cmd_list = [str(p) for p in cmd]
                stdin = kwargs.get("stdin")
                stdout = kwargs.get("stdout")
                stderr = kwargs.get("stderr")

                # Explicit --no-version header query only.
                if (
                    len(cmd_list) == 5
                    and cmd_list[1:4] == ["view", "-h", "--no-version"]
                    and stdin in (None, subprocess.DEVNULL)
                    and stdout == subprocess.PIPE
                    and stderr in (None, subprocess.PIPE, subprocess.DEVNULL)
                    and _resolved_matches(cmd[0], _REAL_BCFTOOLS, path_env)
                    and Path(cmd_list[4]).is_file()
                ):
                    with suppress(OSError, EOFError, zlib.error):
                        return _completed_output(
                            cmd_list, _read_vcf_header_lines(cmd_list[4]), kwargs
                        )

                # bcftools view -H -R <regions.tsv> <vcf.gz>
                if (
                    len(cmd_list) == 6
                    and cmd_list[1:4] == ["view", "-H", "-R"]
                    and stdin in (None, subprocess.DEVNULL)
                    and stdout == subprocess.PIPE
                    and _resolved_matches(cmd[0], _REAL_BCFTOOLS, path_env)
                ):
                    body = _query_vcf_regions_tsv(cmd_list[4], cmd_list[5])
                    if body is not None:
                        text = bool(kwargs.get("text") or kwargs.get("encoding"))
                        stream: Any = (
                            io.StringIO(body)
                            if text
                            else io.BytesIO(body.encode("utf-8"))
                        )
                        empty: str | bytes = "" if text else b""
                        return _CompletedProcess(
                            cmd_list,
                            0,
                            stream,
                            None,
                            stdout_data=body if text else body.encode("utf-8"),
                            stderr_data=empty,
                        )

                # samtools idxstats <bam>
                if (
                    len(cmd_list) == 3
                    and cmd_list[1] == "idxstats"
                    and stdin in (None, subprocess.DEVNULL)
                    and stdout == subprocess.PIPE
                    and stderr in (None, subprocess.PIPE, subprocess.DEVNULL)
                    and _resolved_matches(cmd[0], _REAL_SAMTOOLS, path_env)
                ):
                    stats = _samtools_idxstats_text(cmd_list[2])
                    if stats is not None:
                        return _completed_output(cmd_list, stats, kwargs)

                # bcftools reheader -h <header.txt> <source.vcf.gz> -> PIPE
                if (
                    len(cmd_list) == 5
                    and cmd_list[1:3] == ["reheader", "-h"]
                    and stdin in (None, subprocess.DEVNULL)
                    and stdout == subprocess.PIPE
                    and not (kwargs.get("text") or kwargs.get("encoding"))
                    and _resolved_matches(cmd[0], _REAL_BCFTOOLS, path_env)
                    and Path(cmd_list[3]).is_file()
                    and Path(cmd_list[4]).is_file()
                ):
                    header_path, source_path = cmd_list[3], cmd_list[4]

                    def _emit_reheader(sink: Any) -> None:
                        buf = bytearray(Path(header_path).read_bytes())
                        with gzip.open(source_path, "rb") as src:
                            for line in src:
                                if not line.startswith(b"#"):
                                    buf.extend(line)
                                    while len(buf) >= _BGZF_MAX_BLOCK:
                                        sink.write(
                                            _bgzf_block(bytes(buf[:_BGZF_MAX_BLOCK]))
                                        )
                                        del buf[:_BGZF_MAX_BLOCK]
                        if buf:
                            sink.write(_bgzf_block(bytes(buf)))
                        sink.write(_BGZF_EOF)

                    return _PipeThreadProcess(cmd_list, _emit_reheader)

                # bgzip -dc reading from an open pipe -> PIPE
                if (
                    len(cmd_list) == 2
                    and cmd_list[1] == "-dc"
                    and stdin is not None
                    and hasattr(stdin, "fileno")
                    and stdout == subprocess.PIPE
                    and not (kwargs.get("text") or kwargs.get("encoding"))
                    and _resolved_matches(cmd[0], _REAL_BGZIP, path_env)
                ):
                    dup_fd = os.dup(stdin.fileno())

                    def _emit_decompress(sink: Any) -> None:
                        with os.fdopen(dup_fd, "rb") as raw_in:
                            with gzip.GzipFile(fileobj=raw_in, mode="rb") as gz:
                                while chunk := gz.read(65_536):
                                    sink.write(chunk)

                    return _PipeThreadProcess(cmd_list, _emit_decompress)

        return orig_spawn(self, name, cmd, factory=factory, **kwargs)

    with _guard_terminate_trees((_CompletedProcess, _PipeThreadProcess)):
        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        yield


def _write_bam(lines: list[str], bam_path: Path) -> str:
    if _pysam is not None:
        header_lines = [line for line in lines if line.startswith("@")]
        body_lines = [line for line in lines if not line.startswith("@")]
        header = _pysam.AlignmentHeader.from_text("\n".join(header_lines) + "\n")
        raw = bam_path.with_suffix(".unsorted.bam")
        with _pysam.AlignmentFile(str(raw), "wb", header=header) as out:
            for line in body_lines:
                out.write(_pysam.AlignedSegment.fromstring(line, out.header))
        _pysam.sort("-o", str(bam_path), str(raw))
        raw.unlink(missing_ok=True)
        _pysam.index(str(bam_path))
        return str(bam_path)
    return sam_to_bam(lines, bam_path)


def _build_woman_sample_dir(root: Path, extra_contigs: tuple[str, ...]) -> None:
    rng = random.Random(863)
    seq = "".join(rng.choice("ACGT") for _ in range(3000))
    contigs = {"chr1": seq, "chrY": seq, **dict.fromkeys(extra_contigs, "ACGT")}
    read_contigs = ["chr1", "chrY"]
    if extra_contigs:
        contigs[extra_contigs[-1]] = seq
        read_contigs.append(extra_contigs[-1])
    write_fasta(root / "ref.fa", contigs, assembly="GRCh38")
    lines = ["@HD\tVN:1.6\tSO:unsorted"]
    lines += [f"@SQ\tSN:{chrom}\tLN:{len(bases)}" for chrom, bases in contigs.items()]
    lines.append("@RG\tID:rg\tSM:S")
    lines += [
        f"{chrom}{i}\t0\t{chrom}\t{start}\t60\t100M\t*\t0\t0\t"
        f"{seq[start - 1 : start + 99]}\t{'I' * 100}\tRG:Z:rg"
        for chrom in read_contigs
        for i, start in enumerate(range(500, 2400, 5))
    ]
    bam = _write_bam(lines, root / "woman.bam")
    fast_run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Female")


def _stage_woman_sample(
    dv: Any,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    extra_contigs: tuple[str, ...] = (),
) -> SimpleNamespace:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "dv-gvcf-woman")
    label = f"woman-decoys-{len(extra_contigs)}".encode()
    cached_names = (
        "ref.fa",
        "ref.fa.fai",
        "ref.dict",
        "woman.bam",
        "woman.bam.bai",
        "wgsextract.sample.toml",
    )
    cached = atomic_fixture_cache(
        cache_dir,
        label,
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=cached_names,
        build=lambda root: _build_woman_sample_dir(root, extra_contigs),
    )
    dst = dv.tmp / "hg38"
    dst.mkdir(parents=True, exist_ok=True)
    for name in cached_names:
        shutil.copy2(cached / name, dst / name)
    return SimpleNamespace(ref=str(dst / "ref.fa"), bam=str(dst / "woman.bam"))


@pytest.mark.parametrize("engine", ["image", "wgse-deepvariant"])
def test_gvcf_tells_confident_reference_from_bases_without_reads_863(
    dv, request, engine
):
    """Issue #863: DeepVariant writes bases without reads as 0/0 blocks with
    GQ 0 and MIN_DP 0. --reference-evidence gvcf publishes its gVCF beside
    the unchanged VCF, and those bases read as uncovered, not reference."""
    if engine == "wgse-deepvariant":
        dv = request.getfixturevalue("linux_native")
    outputs = call_with_evidence(dv)

    assert vcf_calls(dv.out / "s_snp.indel.deepvariant.vcf.gz") == dv.sample.calls
    gvcf = outputs[ROLE]
    assert Path(gvcf.path).name == "s_snp.indel.deepvariant.g.vcf.gz"
    assert outputs[INDEX_ROLE].path == gvcf.path + ".tbi"
    assert gvcf.metrics["engine"] == "deepvariant"
    assert gvcf.metrics["quality_model"] == "gq"
    # snp_sample's reads cover 500-2499 at 20x.
    assert evidence_state(gvcf.path, "chr1", 100) is State.UNCOVERED
    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, "chr1", 1000) is State.VARIANT
    assert not (dv.out / deepvariant.WORK_DIRECTORY).exists()


def test_1654_deepvariant_keeps_soft_masked_reference_blocks(dv):
    plain = call_with_evidence(dv, "chr1:900-1100")
    dv.sample.ref = soft_mask_reference(dv.sample.ref, dv.tmp / "masked.fa", 900, 1100)
    dv.out = dv.tmp / "masked"
    masked = call_with_evidence(dv, "chr1:900-1100")

    for role in ("variants", ROLE):
        assert vcf_body(masked[role].path) == vcf_body(plain[role].path)
    assert vcf_calls(masked["variants"].path, "chr1:900-1100") == dv.sample.calls[:1]
    assert evidence_state(masked[ROLE].path, "chr1", 950) is State.CALLABLE_REFERENCE


def test_a_missing_gvcf_is_written_again_by_a_rerun_863(dv):
    """Issue #863: the gVCF and its index are outputs of the final stage. An
    interrupted postprocess_variants reruns alone; a deleted gVCF reruns
    DeepVariant, whose stages' work is gone; nothing missing reruns nothing."""
    dv.deepvariant.fail("postprocess_variants", write=False)
    with pytest.raises(WGSExtractError, match="resume"):
        call(dv, "--reference-evidence", "gvcf")
    assert visible(dv.out) == []
    rerun(dv, "--reference-evidence", "gvcf")
    assert dv.deepvariant.stages() == ["postprocess_variants"]
    gvcf = dv.out / "s_snp.indel.deepvariant.g.vcf.gz"
    assert evidence_state(gvcf, "chr1", 1500) is State.CALLABLE_REFERENCE

    gvcf.unlink()
    rerun(dv, "--reference-evidence", "gvcf")
    assert dv.deepvariant.stages() == STAGES
    assert evidence_state(gvcf, "chr1", 1500) is State.CALLABLE_REFERENCE

    dv.deepvariant.clear()
    assert ROLE in call_with_evidence(dv)
    assert dv.deepvariant.stages() == []


@pytest.mark.parametrize("engine", ["image", "native-0.4.0"])
def test_1103_a_womans_chry_has_no_raw_records_and_is_excluded(
    dv, request, tmp_path_factory, engine
):
    """Issues #1103/#863: ploidy-0 intervals (a woman's chrY) are left out of
    calling, so the gVCF has no records there; its provenance must say they
    were excluded, or they would read as bases nobody could read."""
    if engine == "native-0.4.0":
        dv = request.getfixturevalue("linux_native")
        dv.deepvariant.set_native_version("0.4.0")
    dv.sample = _stage_woman_sample(dv, tmp_path_factory)
    gvcf = call_with_evidence(dv)[ROLE]

    assert gvcf.metrics["sex"] == "F"
    assert gvcf.metrics["ploidy_zero"] == "chrY:1-3000"
    with gzip.open(gvcf.path, "rt", encoding="utf-8") as handle:
        records = [line for line in handle if not line.startswith("#")]
    assert not any(line.startswith("chrY\t") for line in records)
    assert evidence_state(gvcf.path, "chrY", 1500) is State.EXCLUDED_BY_POLICY
    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE


@pytest.mark.parametrize("engine", ["image", "local"])
def test_1491_ploidy_exclusions_do_not_exceed_parallel_command_limit(
    dv, tmp_path_factory, engine, monkeypatch
):
    """A decoy-heavy reference cannot fit its ploidy selection in one argument."""
    decoys = _DECOYS
    dv.sample = _stage_woman_sample(dv, tmp_path_factory, extra_contigs=decoys)
    dv.out = dv.tmp / "calls with spaces"
    if engine == "local":
        monkeypatch.chdir(dv.tmp)
        monkeypatch.setenv("PATH", f"deepvariant/bin{os.pathsep}{os.environ['PATH']}")
        clear_tool_caches()

    gvcf = call_with_evidence(dv)[ROLE]

    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, decoys[-1], 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, "chrY", 1500) is State.EXCLUDED_BY_POLICY


@pytest.mark.parametrize("with_gvcf", [False, True])
def test_1103_bounded_native_call_publishes_full_par_and_ploidy_policy(
    linux_native,
    sex_par,
    with_gvcf,
):
    """#1103: a deletion can reach PAR beyond the requested calling slice."""
    dv = linux_native
    dv.deepvariant.set_native_version("0.4.0")
    dv.sample = sex_par
    dv.sample.ref = str(sex_par.ref)
    fast_run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    boundary = sex_par.boundary
    call(
        dv,
        "--model-type",
        "WGS",
        "--region",
        f"chrX:{boundary - 50}-{boundary}",
        *(["--reference-evidence", "gvcf"] if with_gvcf else []),
    )
    (bed,) = (dv.out / ".deepvariant.policy").glob("par-*.bed")
    # contract: PAR membership tests the full simplified deletion, beyond selection.
    assert bed.read_text(encoding="utf-8") == f"chrX\t{boundary}\t{boundary + 2000}\n"
    names = ["sample_snp.indel.deepvariant.vcf.gz"]
    if with_gvcf:
        names.append("sample_snp.indel.deepvariant.g.vcf.gz")
    for name in names:
        header = _read_vcf_header_lines(str(dv.out / name))
        policy = next(p for row in header.splitlines() if (p := parse_provenance(row)))
        assert policy.record_ploidy("chrX", boundary, boundary) == 1
        assert policy.record_ploidy("chrX", boundary, boundary + 1) == 2
        assert policy.record_ploidy("chrX", boundary + 1, boundary + 1) == 2


def test_a_rerun_over_more_excluded_bases_rewrites_the_gvcf_provenance_863(
    dv, tmp_path_factory
):
    """#863 review: widening a woman's chrY selection leaves every stage
    command alike (chrY isn't called), but the gVCF's provenance must grow
    with it, or the new chrY bases read as not assessed."""
    dv.sample = _stage_woman_sample(dv, tmp_path_factory)
    call_with_evidence(dv, "chr1:1-3000 chrY:1-100")
    gvcf = call_with_evidence(dv, "chr1:1-3000 chrY:1-200")[ROLE]

    assert gvcf.metrics["region"] == "chr1:1-3000,chrY:1-200"
    assert gvcf.metrics["ploidy_zero"] == "chrY:1-200"
    assert evidence_state(gvcf.path, "chrY", 150) is State.EXCLUDED_BY_POLICY


@pytest.mark.parametrize("selection", ["bed", "thousands"])
def test_the_gvcf_records_the_bases_it_assessed_not_the_selection_863(dv, selection):
    """#863 review: a BED --region was recorded by name, so moving or
    editing it changed what a published gVCF assessed, and "1,001" split
    the recorded region apart; either read callable bases as not assessed."""
    if selection == "bed":
        bed = dv.tmp / "target.bed"
        bed.write_text("chr1\t1000\t2000\n", encoding="utf-8")
        region = str(bed)
    else:
        region = "chr1:1,001-2,000"
    gvcf = call_with_evidence(dv, region)[ROLE]
    if selection == "bed":
        bed.unlink()

    assert gvcf.metrics["region"] == "chr1:1001-2000"
    assert evidence_state(gvcf.path, "chr1", 1500) is State.CALLABLE_REFERENCE
    assert evidence_state(gvcf.path, "chr1", 2500) is State.NOT_ASSESSED


def test_turning_on_the_gvcf_in_a_finished_outdir_keeps_the_ram_check_863(
    dv, monkeypatch, ram
):
    """#863 review: --reference-evidence gvcf reruns every stage of a
    finished VCF-only run, but its journal records made the RAM shortfall a
    warning; with nothing kept, the run is refused as a fresh one is."""
    call(dv)
    ram(4 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 4 * GIB)
    dv.deepvariant.clear()
    with pytest.raises(WGSExtractError, match=r"this computer has 4\.0 GiB"):
        call(dv, "--reference-evidence", "gvcf")
    assert dv.deepvariant.stages() == []
