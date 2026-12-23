"""Focused deepvariant staging regressions."""

import argparse
import base64
import gzip
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.disk_volumes import GIB, Volumes
from tests.fake_tool_launchers import require_bare_name_fakes
from tests.fakes._subprocess_shim import (
    _CompletedProcess as _CliCompletedProcess,
)
from tests.fakes._subprocess_shim import (
    _deliver_stream,
)
from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.docker import FakeDocker
from tests.fakes.in_process_dv import enable_in_process_dv, uses_in_process_dv
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_tools,
    sam_to_bam,
    snp_sample,
    vcf_body,
    vcf_calls,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.process_memory import module_cache
from tests.test_deepvariant import (
    CORE_TOOLS,
    _require_core_tools,
    as_cram,
    dv_flags,
    read_names,
    visible,
)
from tests.test_deepvariant import (
    apple as apple,
)
from tests.test_deepvariant import (
    arm64 as arm64,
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
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from wgsextract_cli import api
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.core import containers, process_registry, utils
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.alignment.cram_staging import stage_cram30
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
)

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()
_SAMTOOLS_QUERY_CACHE: dict[tuple[object, ...], str] = module_cache(__name__)


def _file_stamp(path: str) -> tuple[str, int, int] | None:
    try:
        resolved = str(Path(path).resolve())
        st = os.stat(resolved)
    except OSError:
        return None
    return (resolved, st.st_mtime_ns, st.st_size)


def _index_stamp(path: str) -> tuple[str, int, int] | None:
    for suffix in (".bai", ".crai", ".csi"):
        stamp = _file_stamp(f"{path}{suffix}")
        if stamp is not None:
            return stamp
    return None


def _run_pysam_samtools_query(args: list[str]) -> str | None:
    if _pysam is None or len(args) < 2:
        return None
    sub = args[0]
    if sub == "idxstats" and len(args) == 2:
        target = args[1]
        stamp = _file_stamp(target)
        idx = _index_stamp(target)
        if stamp is None or idx is None:
            return None
        key: tuple[object, ...] = ("idxstats", stamp, idx)
        if (cached := _SAMTOOLS_QUERY_CACHE.get(key)) is not None:
            return cached
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                out = str(_pysam.samtools.idxstats(target))
            except Exception:
                return None
            finally:
                _pysam.set_verbosity(prev)
        _SAMTOOLS_QUERY_CACHE[key] = out
        return out

    if (
        sub == "bedcov"
        and len(args) == 8
        and args[1:5] == ["-j", "-d", "1", "--reference"]
    ):
        ref, bed, target = args[5], args[6], args[7]
        ref_stamp = _file_stamp(ref)
        aln_stamp = _file_stamp(target)
        idx_stamp = _index_stamp(target)
        if ref_stamp is None or aln_stamp is None or idx_stamp is None:
            return None
        try:
            bed_bytes = Path(bed).read_bytes()
        except OSError:
            return None
        key = ("bedcov", ref_stamp, bed_bytes, aln_stamp, idx_stamp)
        if (cached := _SAMTOOLS_QUERY_CACHE.get(key)) is not None:
            return cached
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                out = str(_pysam.samtools.bedcov(*args[1:]))
            except Exception:
                return None
            finally:
                _pysam.set_verbosity(prev)
        _SAMTOOLS_QUERY_CACHE[key] = out
        return out

    if (
        sub == "head"
        and len(args) == 8
        and args[1:6] == ["-h", "0", "-n", "1", "--reference"]
    ):
        ref, target = args[6], args[7]
        ref_stamp = _file_stamp(ref)
        aln_stamp = _file_stamp(target)
        if ref_stamp is None or aln_stamp is None:
            return None
        key = ("head", ref_stamp, aln_stamp)
        if (cached := _SAMTOOLS_QUERY_CACHE.get(key)) is not None:
            return cached
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                out = str(_pysam.samtools.head(*args[1:]))
            except Exception:
                return None
            finally:
                _pysam.set_verbosity(prev)
        _SAMTOOLS_QUERY_CACHE[key] = out
        return out

    if sub == "view" and len(args) == 2 and args[1].endswith(".bam"):
        target = args[1]
        stamp = _file_stamp(target)
        if stamp is None or stamp[2] > 2_000_000:
            return None
        key = ("view", stamp)
        if (cached := _SAMTOOLS_QUERY_CACHE.get(key)) is not None:
            return cached
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                out = str(_pysam.samtools.view(target))
            except Exception:
                return None
            finally:
                _pysam.set_verbosity(prev)
        _SAMTOOLS_QUERY_CACHE[key] = out
        return out

    return None


def _install_fast_samtools_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    real_samtools = CORE_TOOLS.get("samtools")
    if _pysam is None or not real_samtools or not cacheable_tool(real_samtools):
        return
    resolved_samtools = Path(real_samtools).resolve()
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(self, name, cmd, *, factory=None, **kwargs):
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if (
            factory is None
            and same_cwd
            and stdin in (None, subprocess.DEVNULL)
            and len(cmd_list) >= 3
            and not kwargs.get("shell")
        ):
            exe = cmd_list[0]
            env = kwargs.get("env")
            path_env = env.get("PATH") if env is not None else None
            candidate = (
                shutil.which(exe, path=path_env)
                if os.sep not in exe and "/" not in exe
                else exe
            )
            if candidate:
                try:
                    is_samtools = Path(candidate).resolve() == resolved_samtools
                except OSError:
                    is_samtools = False
                if is_samtools:
                    out = _run_pysam_samtools_query(cmd_list[1:])
                    if out is not None:
                        text = bool(
                            kwargs.get("text")
                            or kwargs.get("encoding")
                            or kwargs.get("universal_newlines")
                        )
                        stdout_target = kwargs.get("stdout")
                        stderr_target = kwargs.get("stderr")
                        if stderr_target == subprocess.STDOUT:
                            stderr_target = None
                        out_stream, out_data = _deliver_stream(
                            stdout_target,
                            out,
                            text=text,
                            fallback_stream=sys.stdout,
                        )
                        err_stream, err_data = _deliver_stream(
                            stderr_target,
                            "",
                            text=text,
                            fallback_stream=sys.stderr,
                        )
                        return _CliCompletedProcess(
                            cmd_list,
                            0,
                            out_stream,
                            err_stream,
                            stdout_data=out_data,
                            stderr_data=err_data,
                        )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(scope="module")
def _shared_sample(tmp_path_factory: pytest.TempPathFactory) -> argparse.Namespace:
    """Module-scoped read-only sample with one stable reference path so CRAM
    @SQ UR headers stay identical across tests and reuse in-process caches."""
    _require_core_tools()
    root = tmp_path_factory.mktemp("dv-staging-sample")
    return snp_sample(root)


@pytest.fixture(scope="module")
def _shared_crams(_shared_sample: argparse.Namespace) -> dict[str, str]:
    cram_30 = as_cram(_shared_sample, "3.0")
    cram_31 = as_cram(_shared_sample, "3.1")
    cram_31_named_bam = str(Path(_shared_sample.bam).with_name("reads.bam"))
    shutil.copyfile(cram_31, cram_31_named_bam)
    shutil.copyfile(f"{cram_31}.crai", f"{cram_31_named_bam}.crai")
    return {
        "3.0": cram_30,
        "3.1": cram_31,
        "3.1 named .bam": cram_31_named_bam,
    }


@pytest.fixture(scope="module")
def _hla_cram(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    _require_core_tools()
    root = tmp_path_factory.mktemp("dv-staging-hla")
    contig = "HLA-A*01:01:01:01"
    ref = write_fasta(root / "hla.fa", {contig: "ACGT" * 1250})
    lines = ["@HD\tVN:1.6\tSO:unsorted", f"@SQ\tSN:{contig}\tLN:5000"]
    for i in range(49):  # r{i} covers 100i+1 to 100i+50.
        lines.append(
            f"r{i}\t0\t{contig}\t{100 * i + 1}\t60\t50M\t*\t0\t0\t"
            f"{'ACGT' * 12}AC\t{'I' * 50}"
        )
    hla = SimpleNamespace(ref=str(ref), bam=sam_to_bam(lines, root / "hla.bam"))
    cram = as_cram(hla, "3.1")
    return SimpleNamespace(ref=str(ref), bam=hla.bam, cram=cram)


def _install_safe_fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable pysam read-only htslib queries without untimed --version probes."""
    orig_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn
    if fast_spawn is not orig_spawn:

        def _guarded_spawn(self, name, cmd, *args, **kwargs):
            cmd_list = [str(part) for part in cmd]
            if len(cmd_list) == 2 and cmd_list[1] == "--version":
                return orig_spawn(self, name, cmd, *args, **kwargs)
            return fast_spawn(self, name, cmd, *args, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never pass in-process handles (pid <= 0) into OS process-tree cleanup."""
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes):
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid <= 0:
                proc.terminate()
            else:
                real.append(proc)
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(containers, "terminate_trees", _safe_terminate)


@pytest.fixture
def dv(request, tmp_path, monkeypatch, linux_x86, ram, _shared_sample):
    """Per-test FakeDocker/FakeDeepVariant backed by the read-only module sample."""
    ram(64 * GIB)
    require_bare_name_fakes()
    _require_core_tools()
    fake = FakeDeepVariant(
        tmp_path / "deepvariant", CORE_TOOLS["samtools"], CORE_TOOLS["bcftools"]
    )
    docker = FakeDocker(tmp_path / "docker" / "bin", fake.bin)
    docker.add_image(deepvariant.DEFAULT_IMAGE)
    monkeypatch.setenv(
        "PATH", f"{docker.root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)
    monkeypatch.setattr(containers, "OOM_EVENT_GRACE", 0)
    _install_safe_fast_htslib_queries(monkeypatch)
    _install_fast_samtools_queries(monkeypatch)
    if uses_in_process_dv(request.node):
        enable_in_process_dv(monkeypatch, docker, fake)
    _install_safe_terminate(monkeypatch)
    clear_tool_caches()
    return SimpleNamespace(
        sample=_shared_sample,
        deepvariant=fake,
        docker=docker,
        out=tmp_path / "out",
        tmp=tmp_path,
    )


@pytest.fixture
def big_cram(dv, monkeypatch, _shared_crams):
    """Writable per-test copy of CRAM 3.1 so CRAI mutations stay isolated."""
    cram = str(dv.tmp / "v3.1.cram")
    shutil.copyfile(_shared_crams["3.1"], cram)
    shutil.copyfile(f"{_shared_crams['3.1']}.crai", f"{cram}.crai")
    dv.out.mkdir()
    volumes = Volumes(monkeypatch)
    volumes.sizes[Path(cram)] = GIB
    volumes.free[dv.out] = 20
    return SimpleNamespace(path=cram, volumes=volumes)


def call(dv, *options, reads=None, out=None, threads="4"):
    fast_run_wgsextract(
        "call", "small", "--caller", "deepvariant", "--input", str(reads or dv.sample.bam),
        "--ref", dv.sample.ref, "--outdir", str(out or dv.out), "--threads", threads,
        *options,
    )  # fmt: skip


def rerun(dv, *options, **kwargs):
    dv.deepvariant.fail(None)
    dv.deepvariant.clear()
    dv.docker.clear()
    call(dv, *options, **kwargs)


def _read_names(alignment: str, ref: str, *regions: str) -> list[str]:
    if _pysam is None:
        return read_names(alignment, ref, *regions)
    with open(alignment, "rb") as raw:
        mode = "rc" if raw.read(4) == b"CRAM" else "rb"
    with _pysam.AlignmentFile(alignment, mode, reference_filename=ref) as aln:
        if not regions:
            return sorted(
                {
                    read.query_name
                    for read in aln.fetch(until_eof=True)
                    if read.query_name
                }
            )
        return sorted(
            {
                read.query_name
                for region in regions
                for read in aln.fetch(region=region)
                if read.query_name
            }
        )


@needs_tools("samtools")
def test_283_staging_keeps_tp_arrays_that_the_old_decoder_corrupts(
    tmp_path: Path,
) -> None:
    # The pinned DeepVariant Ultima image reports "invalid element_size for
    # tag tp" on read1 of this valid CRAM 3.1's SSE4 rANS-Nx16 block.
    fixture = Path(__file__).with_name("fixtures") / "ultima-tp-rans.cram.b64"
    source = tmp_path / "synthetic.cram"
    source.write_bytes(base64.b64decode(fixture.read_bytes()))
    run_command(["samtools", "index", source])
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "ACGT" * 250})
    work = tmp_path / "stage"
    work.mkdir()
    staged = Path(
        stage_cram30(
            str(source), str(ref), str(work), "1", "chr1:1-1000",
            tool="DeepVariant", why="the old SSE4 rANS decoder corrupts tp",
        )
    )  # fmt: skip
    assert staged.read_bytes()[:6] == b"CRAM\x03\x00"
    expected_tags = [
        "tp:B:C,"
        + ",".join(
            ["0"] * 4097
            + [str(v) for v in bytes.fromhex("00020200020000000002020100020100")]
        ),
        "tp:B:C,17",
    ]
    bodies = []
    for reads in (source, staged):
        output = run_command(
            ["samtools", "view", "-T", ref, reads, "chr1:1-1000"], capture_output=True
        )
        bodies.append(output.stdout)
        assert [
            tag
            for line in output.stdout.splitlines()
            for tag in line.split("\t")[11:]
            if tag.startswith("tp:")
        ] == expected_tags
    assert bodies[0] == bodies[1]


def test_691_calling_profile_reaches_deepvariant_without_a_compatibility_copy(dv):
    from wgsextract_cli.commands.reads.align import run_streamed_alignment

    output = dv.tmp / "calling.cram"
    run_streamed_alignment(
        ["samtools", "view", "-h", dv.sample.bam],
        str(output),
        threads="1",
        memory="64M",
        fmt="CRAM",
        ref=dv.sample.ref,
        duplicates=None,
        output_profile="calling",
    )
    call(dv, reads=str(output))
    (examples,) = dv.deepvariant.runs("make_examples")
    assert Path(examples["reads"]).resolve() == output.resolve()
    assert examples["cram_version"] == [3, 0]
    assert vcf_calls(dv.out / "calling_snp.indel.deepvariant.vcf.gz") == dv.sample.calls
    assert not (dv.out / deepvariant.WORK_DIRECTORY).exists()


@pytest.mark.parametrize("reads", ["bam", "3.0", "3.1", "3.1 named .bam"])
def test_only_cram_31_is_staged_as_indexed_cram_30(dv, _shared_crams, caplog, reads):
    """The images' htslib can't decode CRAM 3.1 (the fake fails on it), so
    those reads, whatever their name, are copied to CRAM 3.0 first."""
    sample = dv.sample
    alignment = sample.bam if reads == "bam" else _shared_crams[reads]
    before = Path(alignment).read_bytes()
    with caplog.at_level("INFO"):
        call(dv, reads=alignment)

    (examples,) = dv.deepvariant.runs("make_examples")
    staged = reads.startswith("3.1")
    assert examples["cram_version"] == (None if reads == "bam" else [3, 0])
    assert (Path(examples["reads"]).name == "reads.cram") == staged
    assert examples["names"] == _read_names(sample.bam, sample.ref)
    assert caplog.text.count("Transcoding CRAM") == staged
    assert (
        vcf_calls(dv.out / f"{Path(alignment).stem}_snp.indel.deepvariant.vcf.gz")
        == sample.calls
    )
    assert not (dv.out / deepvariant.WORK_DIRECTORY).exists()
    assert Path(alignment).read_bytes() == before


def test_1125_direct_cram31_publishes_the_same_indexed_calls(dv, _shared_crams):
    dv.deepvariant.enable_cram31()
    cram = _shared_crams["3.1"]
    call(dv, "--reference-evidence", "gvcf", reads=cram)
    paths = [
        dv.out / name
        for name in (
            "v3.1_snp.indel.deepvariant.vcf.gz",
            "v3.1_snp.indel.deepvariant.g.vcf.gz",
        )
    ]
    staged_bodies = [vcf_body(path) for path in paths]

    dv.deepvariant.clear()
    result = api.call.small(
        api.CallSmallParams(caller="deepvariant",
            input=Path(cram), ref=Path(dv.sample.ref), outdir=dv.out,
            threads=4, reference_evidence="gvcf", direct_cram31=True,
        )
    )  # fmt: skip

    (examples,) = dv.deepvariant.runs("make_examples")
    assert Path(examples["reads"]) == Path(cram)
    assert "deepvariant_direct_cram31" in {warning.code for warning in result.warnings}
    for path, staged in zip(paths, staged_bodies, strict=True):
        assert vcf_body(path) == staged
        indexed = run_command(["tabix", path, "chr1"], capture_output=True)
        assert indexed.stdout.encode() == staged


@pytest.mark.parametrize("start_direct", [False, True])
def test_1125_switching_cram31_mode_does_not_resume_incompatible_examples(
    dv, _shared_crams, caplog, start_direct
):
    dv.deepvariant.enable_cram31()
    cram = _shared_crams["3.1"]
    staged_copy = dv.out / deepvariant.WORK_DIRECTORY / "reads" / "reads.cram"
    first, second = (
        (["--direct-cram31"], []) if start_direct else ([], ["--direct-cram31"])
    )
    dv.deepvariant.fail("call_variants")
    with pytest.raises(WGSExtractError):
        call(dv, *first, reads=cram)
    assert staged_copy.is_file() != start_direct

    with caplog.at_level("INFO"):
        call(dv, *first, "--dry-run", reads=cram)
    assert "Skipping step make_examples" in caplog.text
    dv.deepvariant.clear()
    with pytest.raises(WGSExtractError):
        call(dv, *first, "--force-step", "make_examples", reads=cram)
    assert dv.deepvariant.stages() == ["make_examples", "call_variants"]

    rerun(dv, *second, reads=cram)
    (examples,) = dv.deepvariant.runs("make_examples")
    assert Path(examples["reads"]) == (staged_copy if start_direct else Path(cram))
    assert vcf_calls(dv.out / "v3.1_snp.indel.deepvariant.vcf.gz") == dv.sample.calls


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--direct-cram31"], "requires a CRAM 3.1 input"),
        (["--direct-cram31", "--force-step", "stage_reads"], "no stage_reads step"),
    ],
)
def test_1125_direct_cram31_rejects_nonapplicable_options(dv, options, error):
    with pytest.raises(UsageError, match=error):
        call(dv, *options)


@pytest.mark.parametrize(
    ("region", "expected"),
    [
        (None, []),
        ("chr1:900-1000", ["chr1:900-1000"]),
        ("chr1:1,000", ["chr1:1000-1000"]),  # #1895: grouped single position
        ("chr1", []),
        ("chr1:600-700 chr1:2000-2100", ["chr1:600-700", "chr1:2000-2100"]),
        ("chr1:900-1000 chr1:900-950", ["chr1:900-1000"]),
        ("bed", ["chr1:900-1000"]),
        ("bed.gz", ["chr1:900-1000"]),
        ("bed-mixed", ["chr1:900-1000", "chr1:2000-2100"]),
        ("bedpe", ["chr1:600-2100"]),  # One span from both ends.
    ],
)
def test_staging_keeps_the_reads_of_the_selected_regions(
    dv, _shared_crams, region, expected
):
    cram = _shared_crams["3.1"]
    if region and region.startswith("bed"):
        selection = dv.tmp / ("selection." + region.split("-")[0])
        rows = (
            "chr1\t599\t700\tchr1\t1999\t2100\n"
            if region == "bedpe"
            else "chr1\t899\t1000\nchr1\t899\t950\n"
        )
        if region == "bed.gz":
            with gzip.open(selection, "wt", encoding="utf-8") as stream:
                stream.write(rows)
        else:
            selection.write_text(rows, encoding="utf-8")
        region = str(selection) + (" chr1:2000-2100" if region == "bed-mixed" else "")
    call(dv, *(["-r", region] if region else []), reads=cram)
    (examples,) = dv.deepvariant.runs("make_examples")
    assert examples["cram_version"] == [3, 0]
    assert examples["names"] == _read_names(cram, dv.sample.ref, *expected)


@pytest.mark.parametrize(
    ("selection", "reads"),
    [
        ("HLA-A*01:01:01:01", range(49)),
        ("HLA-A*01:01:01:01:1,001-2,000", range(10, 20)),
        ("HLA-A*01:01:01:01:1,001", [10]),
    ],
)
def test_colon_contigs_select_like_deepvariant_does(dv, _hla_cram, selection, reads):
    """A contig name with colons is a whole contig; a range after it is
    read like DeepVariant (Nucleus) reads it."""
    fast_run_wgsextract(
        "call", "small", "--caller", "deepvariant", "--input", _hla_cram.cram,
        "--ref", _hla_cram.ref, "--outdir", str(dv.out), "-r", selection,
    )  # fmt: skip
    (examples,) = dv.deepvariant.runs("make_examples")
    assert examples["names"] == sorted(f"r{i}" for i in reads)


def test_1895_unknown_literal_contigs_are_rejected_but_bed_rows_are_skipped(
    dv, _shared_crams
):
    cram = _shared_crams["3.1"]
    bed = dv.tmp / "capture.bed"
    bed.write_text(
        "chrUn_stray\t0\t50\nchr1\t899\t1000\nchr1\t949\t1100\n", encoding="utf-8"
    )
    call(dv, "-r", str(bed), reads=cram)
    (examples,) = dv.deepvariant.runs("make_examples")
    assert examples["names"] == _read_names(cram, dv.sample.ref, "chr1:900-1100")

    bed.write_text("chrUn_stray\t0\t50\n", encoding="utf-8")
    dv.docker.clear()
    for region, message in [
        (str(bed), "covers no reference bases"),
        ("chrUn_stray:1-10", "not in the reference"),
        ("chr1 chrUn_stray", "not in the reference"),
        (f"{bed} chrUn_stray:1-10", "not in the reference"),
    ]:
        with pytest.raises(WGSExtractError, match=message):
            call(dv, "-r", region, reads=cram, out=dv.tmp / "refused")
    assert dv.docker.runs() == []


def test_a_relative_region_bed_in_its_own_folder_reaches_the_image(dv, monkeypatch):
    """Regression: a BED beside neither the reads, the reference nor the
    output wasn't mounted, so DeepVariant's image couldn't open it."""
    (dv.tmp / "targets").mkdir()
    (dv.tmp / "targets" / "panel.bed").write_text("chr1\t899\t1100\n", encoding="utf-8")
    monkeypatch.chdir(dv.tmp / "targets")
    call(dv, "-r", "panel.bed")
    assert vcf_calls(dv.out / "s_snp.indel.deepvariant.vcf.gz") == dv.sample.calls[:1]
    assert dv_flags(dv)["regions"] == str(dv.tmp / "targets" / "panel.bed")


def test_missing_region_bed_is_reported_before_docker_runs(dv):
    with pytest.raises(WGSExtractError, match="Invalid DeepVariant region selection"):
        call(dv, "-r", str(dv.tmp / "missing.bed"))
    assert dv.docker.runs() == []


def test_staging_needs_disk_for_the_whole_input_or_the_selected_slices(dv, big_cram):
    big_cram.volumes.sizes[Path(big_cram.path)] = 16 * GIB
    # #690: the requirement counts the CRAM 3.0 copy before anything runs.
    with pytest.raises(WGSExtractError, match=r"requirement: it needs ~\d+ GiB disk"):
        call(dv, reads=big_cram.path)
    assert not list(dv.out.rglob("reads.cram"))
    assert dv.deepvariant.runs("make_examples") == []

    # A region needs only its CRAM slices, and at least 64 MiB.
    call(dv, "-r", "chr1:900-1000", reads=big_cram.path)
    assert dv.deepvariant.runs("make_examples")
    big_cram.volumes.free[dv.out] = 63 / 1024
    # Staging checks its slices itself, past --no-preflight's estimate.
    with pytest.raises(WGSExtractError, match=r"~0\.06 GiB"):
        call(dv, "-r", "chr1:900-1100", "--no-preflight", reads=big_cram.path,
             out=dv.out / "again")  # fmt: skip


@pytest.mark.parametrize("compressed", [False, True])
def test_capture_staging_counts_the_selected_slices_not_the_genome_fraction(
    dv, big_cram, compressed
):
    data = f"0\t1\t100\t100\t0\t{16 * GIB}\n".encode()
    Path(f"{big_cram.path}.crai").write_bytes(
        gzip.compress(data) if compressed else data
    )
    # Staging's own check, past --no-preflight's requirement (#690).
    with pytest.raises(WGSExtractError, match=r"~32\.00 GiB"):
        call(dv, "-r", "chr1:10-20", "--no-preflight", reads=big_cram.path)


@pytest.mark.parametrize(
    "index_data",
    [
        b"",
        b"malformed\n",
        b"0 1 20 100 0 50\nbad trailing row\n",
        b"9 1 20 100 0 50\n",
        gzip.compress(b"0 1 20 100 0 50\n", mtime=0)[:-4],
        b"\x1f\x8b\x08\x00" + bytes(6) + b"\x07",
    ],
)
def test_an_unreadable_crai_bounds_staging_by_the_whole_input(dv, big_cram, index_data):
    """Each of these CRAIs would say 50 bytes (so 64 MiB) were selected."""
    # A missing CRAI is refused before staging (index_missing, #1182).
    Path(f"{big_cram.path}.crai").write_bytes(index_data)
    big_cram.volumes.free[dv.out] = 1.5
    with pytest.raises(WGSExtractError, match=r"~2\.00 GiB"):
        call(dv, "-r", "chr1:10", "--no-preflight", reads=big_cram.path)


def test_crai_slices_follow_the_header_order_and_shared_slices_count_once(
    dv, monkeypatch
):
    """Slices of 1 GiB units: chrM and chr20 share the first one."""
    work = dv.tmp / "two"
    work.mkdir()
    seqs = {"chrM": "ACGT" * 250, "chr20": "TGCA" * 250}
    ref = write_fasta(work / "ref.fa", seqs)
    lines = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chrM\tLN:1000"]
    lines += ["@SQ\tSN:chr20\tLN:1000", "r1\t0\tchrM\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"]
    sample = SimpleNamespace(ref=str(ref), bam=sam_to_bam(lines, work / "two.bam"))
    cram = as_cram(sample, "3.1")
    dv.out.mkdir()
    volumes = Volumes(monkeypatch)
    volumes.free[dv.out] = 350
    Path(f"{cram}.crai").write_text(
        f"0\t1\t100\t100\t10\t{200 * GIB}\n"
        f"1\t1\t100\t100\t10\t{200 * GIB}\n"
        f"1\t101\t20\t500\t10\t{300 * GIB}\n"
        f"1\t121\t20\t900\t10\t{400 * GIB}\n",
        encoding="utf-8",
    )
    for region, needs in [
        ("chr20:11-20 chrM:11-20", "400.00"),
        ("chr20:101-120", "600.00"),
    ]:
        with pytest.raises(WGSExtractError, match=rf"needs ~{needs} GiB"):
            fast_run_wgsextract(
                "call", "small", "--caller", "deepvariant", "--input", cram, "--ref", str(ref),
                "--outdir", str(dv.out), "-r", region, "--no-preflight",
            )  # fmt: skip


@pytest.mark.parametrize("failure", [None, "view", "index", "caller", "cancel"])
def test_staged_reads_are_kept_for_a_rerun_and_removed_after_success(
    dv, _shared_crams, caplog, failure
):
    cram = _shared_crams["3.1"]
    before = Path(cram).read_bytes()
    staged = dv.out / deepvariant.WORK_DIRECTORY / "reads" / "reads.cram"
    if failure in ("view", "index"):
        # A folder where samtools writes makes it fail.
        blocker = staged if failure == "view" else Path(f"{staged}.crai")
        blocker.mkdir(parents=True)
    elif failure == "caller":
        dv.deepvariant.fail("make_examples")
    elif failure == "cancel":
        dv.deepvariant.fail("call_variants", interrupt=os.getpid())
    if failure:
        with pytest.raises(
            KeyboardInterrupt if failure == "cancel" else WGSExtractError
        ):
            call(dv, reads=cram)
        assert visible(dv.out) == []
        assert staged.parent.is_dir()  # Kept for the rerun.
        if failure in ("view", "index"):
            blocker.rmdir()
    caplog.clear()
    with caplog.at_level("INFO"):
        rerun(dv, reads=cram)
    # A rerun stages the reads again only if staging didn't finish.
    assert ("Transcoding CRAM" in caplog.text) == (failure in (None, "view", "index"))
    if failure == "cancel":
        assert dv.deepvariant.stages() == ["call_variants", "postprocess_variants"]
    else:
        (examples,) = dv.deepvariant.runs("make_examples")
        assert examples["reads"] == str(staged)
    assert not staged.parent.parent.exists()
    assert Path(cram).read_bytes() == before
    assert visible(dv.out) == [
        "v3.1_snp.indel.deepvariant.vcf.gz",
        "v3.1_snp.indel.deepvariant.vcf.gz.tbi",
    ]


@pytest.mark.parametrize("fmt", ["CRAM", "BAM"])
def test_cli11_stage_cram30_writes_index_inline_without_second_pass(
    _shared_sample: argparse.Namespace,
    _shared_crams: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fmt: str,
) -> None:
    from typing import Any

    from wgsextract_cli.core.alignment import cram_staging

    seen_cmds: list[list[str]] = []
    real_run = cram_staging.run_command

    def spy_run(cmd: Any, **kwargs: Any) -> Any:
        seen_cmds.append([str(a) for a in cmd])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(cram_staging, "run_command", spy_run)
    work = tmp_path / f"stage_{fmt.lower()}"
    work.mkdir()

    if fmt == "CRAM":
        staged = stage_cram30(
            _shared_crams["3.1"],
            _shared_sample.ref,
            str(work),
            "2",
            None,
            tool="DeepVariant",
            why="test",
        )
    else:
        staged = cram_staging.stage_bam(
            _shared_crams["3.1"],
            _shared_sample.ref,
            str(work),
            "2",
            None,
            tool="pbsv",
        )

    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    assert "--write-index" in cmd
    out_opt = cmd[cmd.index("-o") + 1]
    expected_ext = ".cram.crai" if fmt == "CRAM" else ".bam.bai"
    assert "##idx##" in out_opt and out_opt.endswith(expected_ext)
    assert Path(staged).is_file()
    assert Path(staged + (".crai" if fmt == "CRAM" else ".bai")).is_file()
