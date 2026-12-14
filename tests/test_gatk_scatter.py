"""`call small --caller gatk --scatter`: budgets, ordered gathering and failure isolation, with
GATK faked at its process boundary."""

import errno
import json
import os
import platform
import random
import shutil
import threading
import time
from argparse import Namespace
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.disk_volumes import GIB, Volumes
from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.fakes.gatk import FakeGatk
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fakes.in_process_cli import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import (
    caller_output_names,
    needs_tools,
    require_runnable,
    sam_to_bam,
    vcf_calls,
    write_fasta,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.cli.parser import parse_args
from wgsextract_cli.commands.vcf import callers, gatk_scatter
from wgsextract_cli.core import paths, process_registry, resource_estimates, utils
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.main import main

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PARSER_LOCK = threading.Lock()
_PYSAM_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)
    install_in_process_caller_fakes(monkeypatch)
    cached_lazy_parser()

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=False)
        with _PARSER_LOCK:
            saved = cli_parser.build_parser
            cli_parser.build_parser = _REAL_BUILD_PARSER
            try:
                return cached_lazy_parser()
            finally:
                cli_parser.build_parser = saved

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)


def run_wgsextract(*argv: str) -> None:
    args, _ = parse_args(*cached_lazy_parser(), list(argv))
    args.func(args)


def _reference(tmp_path):
    ref = tmp_path / "ref.fa"
    Path(str(ref) + ".fai").write_text(
        "chr2\t10\t0\t10\t11\nchr1\t20\t0\t20\t21\n", encoding="utf-8"
    )
    return str(ref)


def test_scatter_merges_requests_and_gathers_in_reference_order(tmp_path, monkeypatch):
    monkeypatch.setattr(gatk_scatter, "available_memory", lambda: 24 * 1024**3)
    shards = gatk_scatter.scatter_intervals(
        _reference(tmp_path), "chr1:4-15,chr2:2-8,chr1:10-20", "3"
    )
    assert shards == [
        [("chr2", 2, 8), ("chr1", 4, 4)],
        [("chr1", 5, 12)],
        [("chr1", 13, 20)],
    ]


@pytest.mark.parametrize(
    ("ram", "threads", "workers"), [(12, "4", 2), (64, "2", 2), (1, "4", 1)]
)
def test_scatter_respects_memory_and_cpu_budgets(
    tmp_path, monkeypatch, ram, threads, workers
):
    monkeypatch.setattr(gatk_scatter, "available_memory", lambda: ram * 1024**3)
    shards = gatk_scatter.scatter_intervals(_reference(tmp_path), None, threads)
    assert len(shards) == workers
    flattened = [
        (contig, position)
        for shard in shards
        for contig, start, end in shard
        for position in range(start, end + 1)
    ]
    assert flattened == [
        *(("chr2", position) for position in range(1, 11)),
        *(("chr1", position) for position in range(1, 21)),
    ]


@pytest.mark.parametrize("region", ["unknown", "chr1:0-5", "chr1:9-8", "chr1:1-21"])
def test_scatter_rejects_bad_regions_before_starting_workers(tmp_path, region):
    with pytest.raises(WGSExtractError, match="Invalid GATK scatter region"):
        gatk_scatter.scatter_intervals(_reference(tmp_path), region, "2")


def test_unknown_memory_does_not_start_parallel_jvms(tmp_path, monkeypatch):
    def unavailable():
        raise OSError("no memory measurement")

    monkeypatch.setattr(gatk_scatter, "available_memory", unavailable)
    assert len(gatk_scatter.scatter_intervals(_reference(tmp_path), None, "8")) == 1


@pytest.fixture(scope="module")
def ultima(tmp_path_factory) -> Namespace:
    """Flow-aware Ultima reads (FO, tp, t0) over chr2 and chr1, in that
    reference order, each with a homozygous SNP at 1,000; and the same reads
    as an Illumina BAM."""
    require_runnable("samtools")
    work = tmp_path_factory.mktemp("ultima")
    rng = random.Random(3)
    seqs = {
        c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in ("chr2", "chr1")
    }
    ref = write_fasta(work / "ref.fa", seqs)
    run_command(["samtools", "faidx", str(ref)])
    run_command(["samtools", "dict", "-o", str(work / "ref.dict"), str(ref)])
    calls = []
    for read_group in ("ULTIMA\tFO:TGCA", "ILLUMINA"):
        lines = ["@HD\tVN:1.6\tSO:unsorted"]
        lines += [f"@SQ\tSN:{c}\tLN:3000" for c in seqs]
        lines.append(f"@RG\tID:rg\tSM:S\tPL:{read_group}")
        for contig, seq in seqs.items():
            alt = {"A": "C", "C": "G", "G": "T", "T": "A"}[seq[999]]
            sample = seq[:999] + alt + seq[1000:]
            calls.append((contig, "1000", seq[999], alt, "1/1"))
            for i, start in enumerate(range(800, 1100, 5)):
                lines.append(
                    f"{contig}{i}\t{16 if i % 2 else 0}\t{contig}\t{start}\t60\t100M"
                    f"\t*\t0\t0\t{sample[start - 1 : start + 99]}\t{'I' * 100}"
                    f"\ttp:B:c{',0' * 100}\tt0:Z:{'I' * 100}\tRG:Z:rg"
                )
        name = "ultima" if read_group != "ILLUMINA" else "illumina"
        sam_to_bam(lines, work / f"{name}.bam")
    return Namespace(
        ref=str(ref),
        bam=str(work / "ultima.bam"),
        illumina=str(work / "illumina.bam"),
        calls=calls[:2],
    )


@pytest.fixture
def gatk(tmp_path, monkeypatch) -> FakeGatk:
    """GATK at its process boundary (see FakeGatk), with RAM for 4 workers."""
    require_bare_name_fakes()
    require_runnable("samtools", "bcftools", "tabix")
    bcftools = shutil.which("bcftools") or pytest.skip("bcftools is not on PATH")
    bindir = tmp_path / "bin"
    fake = FakeGatk(bindir, bcftools)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    # The fake runs anywhere; real GATK is refused on Linux ARM64 (#236).
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    clear_tool_caches()
    monkeypatch.setattr(gatk_scatter, "available_memory", lambda: 24 * 1024**3)
    return fake


def _scatter(
    capsys, ultima: Namespace, tmp_path: Path, *extra: str
) -> tuple[dict, str]:
    """`call small --caller gatk --scatter` through the CLI: its --json result manifest and log."""
    try:
        main(["call", "small", "--caller", "gatk", "--scatter", "--input", ultima.bam, "--ref", ultima.ref,
              "--outdir", str(tmp_path / "out"), *extra, "--json"])  # fmt: skip
    except SystemExit:
        pass
    captured = capsys.readouterr()
    return json.loads(captured.out), captured.err


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.parametrize("custom_temp", [False, True], ids=["outdir", "tmp-dir"])
@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_scatter_gathers_shards_in_reference_order(
    ultima, gatk, tmp_path, monkeypatch, capsys, custom_temp, platform
):
    """chr2's shard finishes last but is gathered first. On Windows each worker
    gets native paths; with --tmp-dir on another volume the gathered VCF is
    published from beside the output, not moved across volumes."""
    monkeypatch.setattr(paths, "sys", Namespace(platform=platform))
    gatk.set(windows=platform == "win32", on_contig={"chr2": "slow"})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    replace = Path.replace

    def other_volume(source, target):
        if Path(source).is_relative_to(scratch) != Path(target).is_relative_to(scratch):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", other_volume)
    temp = ["--tmp-dir", str(scratch)] if custom_temp else []
    result, log = _scatter(capsys, ultima, tmp_path, "--threads", "2", *temp)

    assert result["status"] == "ok", result["error"]
    output = tmp_path / "out" / "ultima_snp.indel.gatk.vcf.gz"
    assert vcf_calls(output) == ultima.calls
    assert vcf_calls(output, "chr1") == ultima.calls[1:]  # the index is current
    assert "can change annotations and genotypes" in log
    runs = gatk.runs()
    assert len(runs) == 2
    for argv in runs:
        # contract: the preflight budgets one CPU and a 6 GiB JVM per worker.
        assert "-Xmx4g" in argv[argv.index("--java-options") + 1]
        assert argv[argv.index("--native-pair-hmm-threads") + 1] == "1"
        assert argv[argv.index("--flow-mode") + 1] == "ADVANCED"
    assert caller_output_names(output.parent) == [
        "manifests",
        "ultima_snp.indel.gatk.vcf.gz",
        "ultima_snp.indel.gatk.vcf.gz.tbi",
    ]
    assert (
        output.parent / "manifests" / "ultima_snp.indel.gatk.vcf.manifest.json"
    ).is_file()
    assert list(scratch.iterdir()) == []


@needs_tools("gatk", "samtools", "bcftools", "tabix")
def test_1125_scattered_ultima_whole_contig_cram_matches_bam(
    ultima, tmp_path, caplog, monkeypatch
):
    if callers._gatk_version() != "4.6.2.0":
        pytest.skip("requires the qualified GATK version")
    monkeypatch.setattr(gatk_scatter, "available_memory", lambda: 16 * GIB)
    ref = tmp_path / "mixed.fa"
    ref.write_text(
        Path(ultima.ref).read_text(encoding="utf-8").replace(">chr1\n", ">1\n"),
        encoding="utf-8",
    )
    run_command(["samtools", "faidx", ref])
    sam = run_command(
        ["samtools", "view", "-h", ultima.bam], capture_output=True
    ).stdout
    source = sam_to_bam(
        sam.replace("\tSN:chr1\t", "\tSN:1\t")
        .replace("\tchr1\t", "\t1\t")
        .splitlines(),
        tmp_path / "mixed.bam",
    )
    cram = tmp_path / "ultima.cram"
    run_command(
        [
            "samtools", "view", "-C", "-T", ref,
            "--output-fmt-option", "version=3.0", "-o", cram, source,
        ]
    )  # fmt: skip
    run_command(["samtools", "index", cram])
    staged = tmp_path / "staged.bam"
    run_command(
        [
            "samtools", "view", "-bh", "-M", "-T", ref, "-o", staged, cram,
            "chr2", "1",
        ]
    )  # fmt: skip
    run_command(["samtools", "index", staged])
    caplog.set_level("INFO")
    for mode, path in (("staged", staged), ("direct", cram)):
        run_wgsextract(
            "call", "small", "--caller", "gatk", "--scatter", "--input", str(path), "--ref", str(ref),
            "--outdir", str(tmp_path / mode), "--threads", "2", "--region", "chr2,1",
        )  # fmt: skip
    assert "Reading indexed CRAM directly" in caplog.text
    bodies = [
        run_command(
            [
                "bcftools",
                "view",
                "-H",
                tmp_path / mode / f"{base}_snp.indel.gatk.vcf.gz",
            ],
            capture_output=True,
        ).stdout
        for mode, base in (("staged", "staged"), ("direct", "ultima"))
    ]
    assert bodies[0] and bodies[0] == bodies[1]


def test_scatter_that_fits_one_worker_runs_one_gatk(ultima, gatk, tmp_path, capsys):
    result, log = _scatter(capsys, ultima, tmp_path, "--threads", "1")
    assert result["status"] == "ok", result["error"]
    assert vcf_calls(tmp_path / "out" / "ultima_snp.indel.gatk.vcf.gz") == ultima.calls
    assert len(gatk.runs()) == 1
    assert "using the unscattered path" in log


def test_scatter_requires_flow_aware_input(ultima, gatk, tmp_path, capsys):
    illumina = Namespace(ref=ultima.ref, bam=ultima.illumina)
    result, _log = _scatter(capsys, illumina, tmp_path, "--threads", "2")
    assert result["status"] == "failed"
    assert "requires flow-aware Ultima" in result["error"]["message"]
    assert gatk.runs() == []


def test_worker_failure_stops_peers_and_preserves_existing_output(
    ultima, gatk, tmp_path, capsys
):
    """chr1's worker and its Java child are stopped when chr2's fails; the
    previous VCF and index stay, and nothing is gathered."""
    # Real two-process launcher+child tree where the launcher reaps its child
    # (as GATK's Python wrapper does) and then stays alive so _stop_worker must
    # genuinely terminate both child and launcher without stalling 4s on a zombie.
    gatk.set(on_contig={"chr2": "fail", "chr1": "hang"})
    python_tool(
        gatk.pids.parent,
        "gatk",
        f"""\
import os, subprocess, sys, time

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("The Genome Analysis Toolkit (GATK) v4.6.2.0")
    sys.exit(0)
if args[:1] == ["--java-options"]:
    args = args[2:]
opts = dict(zip(args[1::2], args[2::2]))
intervals = open(opts["-L"], encoding="utf-8").read().split()
pids_path = {str(gatk.pids)!r}
if any(i.split(":")[0] == "chr1" for i in intervals):
    java = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(pids_path, "a", encoding="utf-8") as pids:
        pids.write(f"{{os.getpid()}} {{java.pid}}\\n")
    java.wait(timeout=60)
    time.sleep(60)
if any(i.split(":")[0] == "chr2" for i in intervals):
    while not os.path.exists(pids_path):
        time.sleep(0.01)
    sys.exit("chr2 failed")
""",
    )
    output = tmp_path / "out" / "ultima_snp.indel.gatk.vcf.gz"
    output.parent.mkdir()
    output.write_text("existing output", encoding="utf-8")
    Path(f"{output}.tbi").write_text("existing index", encoding="utf-8")
    started = time.monotonic()
    result, _log = _scatter(capsys, ultima, tmp_path, "--threads", "2")

    assert result["status"] == "failed"
    assert "chr2 failed" in result["error"]["message"]
    assert time.monotonic() - started < 30
    launcher, java = map(int, gatk.pids.read_text(encoding="utf-8").split())
    assert _gone(launcher) and _gone(java)
    assert output.read_text(encoding="utf-8") == "existing output"
    assert Path(f"{output}.tbi").read_text(encoding="utf-8") == "existing index"


def test_gatk_scatter_rejects_gpu_before_any_work(gatk, tmp_path):
    with pytest.raises(UsageError, match="cannot be combined"):
        run_wgsextract("call", "small", "--caller", "gatk", "--scatter", "--gpu", "--input",
                       str(tmp_path / "missing.bam"))  # fmt: skip
    assert gatk.runs() == []


def test_atomic_scatter_publishes_an_index_of_the_new_vcf(
    ultima, gatk, tmp_path, capsys
):
    output = tmp_path / "out" / "ultima_snp.indel.gatk.vcf.gz"
    output.parent.mkdir()
    output.write_text("previous VCF", encoding="utf-8")
    Path(f"{output}.tbi").write_text("previous index", encoding="utf-8")
    result, _log = _scatter(
        capsys, ultima, tmp_path, "--threads", "2", "--atomic-output"
    )
    assert result["status"] == "ok", result["error"]
    assert vcf_calls(output, "chr1") == ultima.calls[1:]


def test_scatter_preflight_counts_all_worker_heaps(tmp_path):
    estimate = resource_estimates.estimate_resources(
        "gatk", input_paths=[], output_dir=str(tmp_path), threads="2", gatk_workers=2
    )
    assert estimate.resources[0].components == {"caller": 12 * 1024**3}


def test_scatter_preflight_charges_staging_to_output_not_java_volume(
    tmp_path, monkeypatch
):
    mib = 1024**2
    volumes = Volumes(monkeypatch)
    results, java = tmp_path / "results", tmp_path / "java-temp"
    results.mkdir()
    java.mkdir()
    volumes.free[results] = 15 * mib / GIB
    volumes.free[java] = 100
    sample = tmp_path / "sample.bam"
    sample.write_bytes(b"BAM")
    volumes.sizes[sample] = 100 * mib
    estimate = resource_estimates.estimate_resources(
        "gatk",
        input_paths=[str(sample)],
        output_dir=str(results),
        temp_dir=str(java),
        threads="2",
        gatk_workers=2,
    )
    output_disk, java_disk = estimate.resources[1:]
    assert output_disk.status == "LOW"
    assert output_disk.components["scatter_parts"] == 10 * mib
    assert output_disk.components["scatter_indexes"] > 0
    assert output_disk.paths == (str(results),)
    assert java_disk.components == {"temporary": 20 * mib}
    assert java_disk.status == "OK"


@needs_tools("bcftools", "tabix")
@pytest.mark.parametrize(
    ("shards", "shard_rows", "expected"),
    [
        (
            [[("chr1", 1, 1000)], [("chr1", 1001, 2000)]],
            {
                "000000": [
                    "chr1\t999\t.\tACGT\tA\t50\tPASS\t.\tGT\t0/1",
                    "chr1\t1000\t.\tC\tT\t50\tPASS\t.\tGT\t0/1",
                ],
                "000001": [
                    "chr1\t999\t.\tACGT\tA\t50\tPASS\t.\tGT\t0/1",
                    "chr1\t1005\t.\tG\tA\t50\tPASS\t.\tGT\t0/1",
                ],
            },
            [
                ("chr1", "999", "ACGT", "A", "0/1"),
                ("chr1", "1000", "C", "T", "0/1"),
                ("chr1", "1005", "G", "A", "0/1"),
            ],
        ),
        (
            [[("chr1", 1, 1000)], [("chr1", 1001, 2000)]],
            {
                "000000": ["chr1\t999\t.\tACGT\tA\t50\tPASS\t.\tGT\t0/1"],
                "000001": [
                    "chr1\t999\t.\tACGT\tA\t50\tPASS\t.\tGT\t0/1",
                    "chr1\t1005\t.\tG\tA\t50\tPASS\t.\tGT\t0/1",
                ],
            },
            [
                ("chr1", "999", "ACGT", "A", "0/1"),
                ("chr1", "1005", "G", "A", "0/1"),
            ],
        ),
        (
            [[("chr1", 1, 1000)], [("chr1", 1001, 2000)], [("chr1", 2001, 3000)]],
            {
                "000000": ["chr1\t999\t.\tACGT\tA\t50\tPASS\t.\tGT\t0/1"],
                "000001": ["chr1\t999\t.\tACGT\tA\t50\tPASS\t.\tGT\t0/1"],
                "000002": ["chr1\t2005\t.\tG\tA\t50\tPASS\t.\tGT\t0/1"],
            },
            [
                ("chr1", "999", "ACGT", "A", "0/1"),
                ("chr1", "2005", "G", "A", "0/1"),
            ],
        ),
    ],
    ids=[
        "boundary-indel-with-trailing-snp",
        "boundary-indel-deduplicated",
        "empty-shard-after-boundary-clip",
    ],
)
def test_2638_scatter_clips_boundary_spanning_indels_without_duplicates_or_sort_crash(
    tmp_path, monkeypatch, shards, shard_rows, expected
):
    """Mid-contig scatter shards overlap on boundary-spanning deletions; each
    shard must keep only POS values it owns before `bcftools concat`."""
    bcftools = shutil.which("bcftools") or pytest.skip("bcftools is not on PATH")
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(shard_rows), encoding="utf-8")
    launcher = python_tool(
        tmp_path / "bin",
        "fake-gatk-boundary",
        f"""\
import json, pathlib, subprocess, sys
args = sys.argv[1:]
out = args[args.index("-O") + 1]
prefix = pathlib.Path(out).name.split(".", 1)[0]
rows = json.loads(pathlib.Path({str(payload)!r}).read_text(encoding="utf-8"))[prefix]
header = (
    "##fileformat=VCFv4.2\\n"
    "##contig=<ID=chr1,length=3000>\\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\\n'
    "#CHROM\\tPOS\\tID\\tREF\\tALT\\tQUAL\\tFILTER\\tINFO\\tFORMAT\\tS\\n"
)
vcf = header + "".join(r + "\\n" for r in rows)
subprocess.run([{bcftools!r}, "view", "-Oz", "-o", out], input=vcf, text=True, check=True)
""",
    )
    launcher_resolved = launcher.resolve()
    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=3000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    if _pysam is not None:
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            name: str,
            cmd: Sequence[str],
            *,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if _pysam is None:
                return prev_spawn(self, name, cmd, factory=factory, **kwargs)
            cmd_list = [str(part) for part in cmd]
            if cmd_list and os.path.isabs(cmd_list[0]):
                try:
                    matched = Path(cmd_list[0]).resolve() == launcher_resolved
                except OSError:
                    matched = False
                if matched and "-O" in cmd_list:
                    out = cmd_list[cmd_list.index("-O") + 1]
                    prefix = Path(out).name.split(".", 1)[0]
                    rows = shard_rows[prefix]
                    vcf = header + "".join(r + "\n" for r in rows)
                    with _PYSAM_LOCK:
                        with _pysam.BGZFile(out, "wb") as sink:
                            sink.write(vcf.encode("utf-8"))
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"), "", text=False, fallback_stream=None
                    )
                    return _CompletedProcess(
                        cmd_list, 0, out_stream, None, stdout_data=out_data
                    )
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    work = tmp_path / "work"
    gatk_tmp = tmp_path / "gatk-tmp"
    out_dir = tmp_path / "out"
    work.mkdir()
    gatk_tmp.mkdir()
    out_dir.mkdir()
    output = out_dir / "sample_snp.indel.gatk.vcf.gz"

    gatk_scatter.call_scattered(
        [str(launcher), "HaplotypeCaller"],
        shards,
        str(output),
        work,
        str(gatk_tmp),
    )

    assert vcf_calls(output) == expected
    assert vcf_calls(output, "chr1:999-2010") == expected
    assert sorted(p.name for p in work.glob("*.vcf.gz")) == [
        f"{index:06d}.vcf.gz" for index in range(len(shards))
    ]


def test_2638_gatk_gather_rejects_mismatched_shard_columns(tmp_path):
    from io import BytesIO

    from wgsextract_cli.commands.vcf._gatk_gather import stream_bounded_shards

    first = tmp_path / "000000.vcf"
    second = tmp_path / "000001.vcf"
    first.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    second.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS2\n"
        "chr1\t20\t.\tC\tT\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sample columns do not match"):
        stream_bounded_shards(
            [(str(first), [("chr1", 1, 15)]), (str(second), [("chr1", 16, 30)])],
            BytesIO(),
        )
