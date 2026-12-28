"""``align`` and ``realign`` with WGS Extract's Apple Silicon aligner builds
(wgse-bwa, wgse-bwa-mem3, wgse-minimap2) on PATH, and with bwa-mem3.

Most tests fake the builds at their boundary: a ``wgse-bwa`` that answers
``capabilities --json`` and otherwise runs the real bwa under its own name,
as the real build does (its ``@PG`` CL names ``wgse-bwa`` and its backend
option). The fake bwa-mem3 runs the real bwa or bwa-mem2 whose records its
``--compat`` mode writes. Apple Silicon, its GPU and the Mac's RAM are the
mocked platform. The real-Metal #747 case instead uses the installed build
and mocks only psutil; it skips when that hardware/build is unavailable.

Shared fixtures and helpers remain here; focused GPU-memory, mem3, Linux and
minimap2 cases live in the sibling test_native_aligners_* modules.
"""

import json
import random
import shlex
import shutil
from argparse import Namespace
from functools import cache
from pathlib import Path

import psutil
import pytest

from tests.alignment_test_helpers import _args as _realign_args
from tests.alignment_test_helpers import _old_alignment
from tests.fake_tool_launchers import HOST_IS_WINDOWS, only_tools, python_tool
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.htslib_helpers import write_fasta
from tests.prepared_data import (
    cacheable_tool,
    copy_prepared,
    prepared_files,
    sparse_truncate,
)
from tests.test_alignment_commands import _programs, _samtools, _short_reads
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from wgsextract_cli.commands.alignment.short_reads import short_read_aligner
from wgsextract_cli.commands.reads import realign
from wgsextract_cli.core import bwa_mem2, native_aligners, results
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.alignment.memory import (
    bwa_gpu_memory,
    estimate_mapping_memory,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import UsageError

GIB = 1024**3
_BASH = None if HOST_IS_WINDOWS else shutil.which("bash")

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)


_FAKE_BUILD = """\
import os, sys

args = sys.argv[1:]
if args[:1] == ["capabilities"]:
    sys.stdout.write({capabilities!r})
    sys.exit({status})
backend = args[:2] if args[:1] == ["--backend"] else []
os.execv({real!r}, [" ".join([{name!r}, *backend]), *args[len(backend):]])
"""


def _capabilities(tool, **overrides):
    document = {
        "schema_version": 1,
        "version": {
            "bwa": "0.7.1",
            "bwa-mem2": "0.5.0",
            "bwa-mem3": "0.4.2",
            "minimap2": "0.1.0",
        }[tool],
        "engine": tool,
        "engine_version": {
            "bwa": "0.7.19",
            "bwa-mem2": "2.3",
            "bwa-mem3": "0.16.0",
            "minimap2": "2.31-r1302",
        }[tool],
        "qualified": False,
        "metal_available": tool != "minimap2",
        "metal_hardware_supported": tool != "minimap2",
        "cpu_available": True,
    }
    document.update(overrides)
    return json.dumps(document) + "\n"


def _install_build(bindir, engine, capabilities=None, status=0, real=None):
    """A wgse-<engine> in bindir running the real ``real`` (else ``engine``)."""
    name = f"wgse-{engine}"
    caps = _capabilities(engine) if capabilities is None else capabilities
    real_path = str((bindir / (real or engine)).resolve())
    if _BASH is not None:
        bindir.mkdir(parents=True, exist_ok=True)
        path = bindir / name
        path.write_text(
            f"#!{_BASH}\n"
            'if [ "${1-}" = "capabilities" ]; then\n'
            f"  printf '%s' {shlex.quote(caps)}\n"
            f"  exit {int(status)}\n"
            "fi\n"
            f"argv0={shlex.quote(name)}\n"
            'if [ "${1-}" = "--backend" ]; then\n'
            '  argv0="$argv0 $1 $2"\n'
            "  shift 2\n"
            "fi\n"
            f'exec -a "$argv0" {shlex.quote(real_path)} "$@"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path
    source = _FAKE_BUILD.format(
        capabilities=caps,
        status=status,
        real=real_path,
        name=name,
    )
    return python_tool(bindir, name, source)


@pytest.fixture
def apple_silicon(monkeypatch, ram):
    """An Apple Silicon Mac with 64 GiB of RAM."""
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Darwin", machine=lambda: "arm64"),
    )
    ram(64 * GIB)


@pytest.fixture
def linux_x86_64(monkeypatch, ram):
    """A Linux x86-64 computer with 64 GiB of RAM."""
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Linux", machine=lambda: "x86_64"),
    )
    ram(64 * GIB)


def _cuda_capabilities(tool, cuda_available=True):
    """A Linux build's capabilities (#674): CUDA, never Metal."""
    return _capabilities(
        tool,
        version="0.10.0",
        metal_available=False,
        metal_hardware_supported=False,
        cuda_available=cuda_available,
        cuda_hardware_supported=cuda_available,
    )


@pytest.fixture
def bwa_bin(request):
    return only_tools(request, "bwa", "samtools")


def _run(*argv):
    """Run a command line; its result (metrics, warnings, tools)."""
    cmd = " ".join(argv[:2]) if argv[:1] == ("reads",) else argv[0]
    result = results.CommandResult(command=cmd)
    with results.collecting(result):
        fast_run_wgsextract(*argv)
    result.finalize()
    return result


def _align(reads, out, *options, memory="1G"):
    memory_options = ["--memory", memory] if memory is not None else []
    result = _run(
        "reads", "align", "--r1", reads.r1, "--r2", reads.r2, "--ref", reads.ref,
        "--outdir", str(out), "--threads", "2", *memory_options, *options,
    )  # fmt: skip
    (bam,) = out.glob("*_aligned.bam")
    return str(bam), result


def _mapper(bam, program="bwa"):
    """The CL of the alignment's mapper's @PG line."""
    (line,) = [p for p in _programs(bam) if f"\tID:{program}\t" in p]
    return line.split("\tCL:")[1]


def _sort_memory(bam):
    (line,) = [p for p in _programs(bam) if "CL:samtools sort" in p]
    words = line.split("\tCL:")[1].split()
    return words[words.index("-m") + 1]


def _run_realign(source, ref, outdir, **options):
    result = results.CommandResult(command="reads realign")
    with results.collecting(result):
        realign.run(_realign_args(source, ref=ref, outdir=str(outdir), **options))
    result.finalize()
    return result


def _native(result):
    return {k: v for k, v in result.metrics.items() if k.startswith("native_")}


@pytest.fixture(scope="module")
def _upstream_bwa_records(tmp_path_factory):
    """Upstream ``bwa mem`` records on the prepared short-read dataset
    without ``samblaster`` (matching ``bwa_bin``)."""
    from wgsextract_cli.commands.alignment import common, preparation

    if not shutil.which("bwa") or not shutil.which("samtools"):
        pytest.skip("bwa/samtools missing")
    root = tmp_path_factory.mktemp("native-aligners-bwa-baseline")
    reads = _prepared_short_reads(root, index_bwa=True)
    memory = psutil.virtual_memory()._replace(total=64 * GIB, available=64 * GIB)
    resolve = common.get_tool_path

    def no_samblaster(tool):
        return None if tool == "samblaster" else resolve(tool)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(psutil, "virtual_memory", lambda: memory)
        mp.setattr(common, "get_tool_path", no_samblaster)
        mp.setattr(preparation, "get_tool_path", no_samblaster)
        bam, _ = _align(reads, root / "off", "--native-aligners", "off")
    return _samtools("view", bam)


@pytest.mark.usefixtures("apple_silicon")
def test_auto_aligns_with_wgse_bwa_on_metal_and_names_it(tmp_path, bwa_bin):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa")

    native_bam, native = _align(reads, tmp_path / "auto")
    upstream_bam, upstream = _align(reads, tmp_path / "off", "--native-aligners", "off")

    assert _mapper(native_bam).startswith("wgse-bwa --backend auto mem ")
    assert _mapper(upstream_bam).startswith("bwa mem ")
    assert _samtools("view", native_bam) == _samtools("view", upstream_bam)
    assert native.metrics["aligner"] == upstream.metrics["aligner"] == "bwa"
    assert _native(native) == {
        "native_aligner": "wgse-bwa",
        "native_aligner_version": "0.7.1",
        "native_aligner_source": "path",
        "native_aligner_backend": "metal",
    }
    assert native.provenance.tools["wgse-bwa"] == "0.7.1"
    assert _native(upstream) == {} and "wgse-bwa" not in upstream.provenance.tools
    assert not native.warnings


@pytest.mark.usefixtures("linux_x86_64")
def test_linux_aligns_with_wgse_bwa_on_cuda_and_names_it(
    tmp_path, bwa_bin, _upstream_bwa_records
):
    # #674: wgse-bwa's CUDA backend, used as the Metal one is.
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa", _cuda_capabilities("bwa"))

    native_bam, native = _align(reads, tmp_path / "auto")

    assert _mapper(native_bam).startswith("wgse-bwa --backend auto mem ")
    assert _samtools("view", native_bam) == _upstream_bwa_records
    assert _native(native) == {
        "native_aligner": "wgse-bwa",
        "native_aligner_version": "0.10.0",
        "native_aligner_backend": "cuda",
    }
    assert not native.warnings


@pytest.mark.usefixtures("linux_x86_64")
def test_linux_without_a_usable_nvidia_gpu_runs_wgse_bwa_on_the_cpu(tmp_path, bwa_bin):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa", _cuda_capabilities("bwa", cuda_available=False))

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa mem ")
    assert result.metrics["native_aligner_backend"] == "cpu"


def test_linux_arm64_aligns_with_wgse_bwa_on_the_cpu(
    tmp_path, bwa_bin, monkeypatch, ram, _upstream_bwa_records
):
    # #672: the linux-aarch64 build has no CUDA backend; its CPU backend's NEON
    # steps write bwa's exact records.
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Linux", machine=lambda: "aarch64"),
    )
    ram(64 * GIB)
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa", _cuda_capabilities("bwa", cuda_available=False))

    native_bam, native = _align(reads, tmp_path / "auto")

    assert _mapper(native_bam).startswith("wgse-bwa mem ")
    assert _samtools("view", native_bam) == _upstream_bwa_records
    assert _native(native) == {
        "native_aligner": "wgse-bwa",
        "native_aligner_version": "0.10.0",
        "native_aligner_backend": "cpu",
    }
    assert not native.warnings


@pytest.mark.usefixtures("linux_x86_64")
def test_linux_uses_no_apple_silicon_only_build(bwa_bin):
    # Only wgse-bwa is built for Linux; a wgse-bwa-mem2 on PATH is not used.
    _install_build(bwa_bin, "bwa-mem2", _cuda_capabilities("bwa-mem2"), real="bwa")

    assert native_aligners.find_native_aligner("bwa-mem2", "auto") is None


@pytest.mark.usefixtures("apple_silicon")
def test_config_turns_native_aligners_off(tmp_path, bwa_bin, monkeypatch):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa")
    monkeypatch.setitem(settings, "native_aligners", "off")

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("bwa mem ")
    assert _native(result) == {}


def test_a_bad_native_aligners_setting_is_refused(tmp_path, monkeypatch):
    reads = _prepared_short_reads(tmp_path)
    monkeypatch.setitem(settings, "native_aligners", "always")

    with pytest.raises(UsageError, match="must be one of auto, off"):
        _align(reads, tmp_path / "out")


@pytest.mark.parametrize("machine", [("Darwin", "x86_64"), ("Windows", "AMD64")])
def test_other_computers_align_with_upstream_bwa(
    tmp_path, bwa_bin, monkeypatch, machine
):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    system, arch = machine
    # Intel Macs ignore the native build, but Windows x64 uses it when installed.
    if system == "Darwin":
        _install_build(bwa_bin, "bwa")
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: system, machine=lambda: arch),
    )

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("bwa mem ")
    assert _native(result) == {} and not result.warnings


def test_issue1119_windows_aligns_with_wgse_bwa_on_path(tmp_path, bwa_bin, monkeypatch):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa", _cuda_capabilities("bwa"))
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Windows", machine=lambda: "AMD64"),
    )

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa mem ")
    assert result.metrics["native_aligner"] == "wgse-bwa"
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert not result.warnings


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize(
    ("capabilities", "status", "reason"),
    [
        ("", 1, "exited with 1"),
        ("wgse-bwa 0.7.1\n", 0, "did not print JSON"),
        ('["bwa"]\n', 0, "did not print an object"),
        (_capabilities("bwa", schema_version=2), 0, "schema_version 2"),
        (_capabilities("bwa", version="0.6.0"), 0, "older than the required 0.7.0"),
        (_capabilities("bwa", version="0.8.0-rc1"), 0, "older than the required"),
        (_capabilities("bwa", engine="bwa-mem2"), 0, "engine 'bwa-mem2'"),
        (_capabilities("bwa", cpu_available=False), 0, "no CPU backend"),
    ],
)
def test_an_unusable_build_warns_and_upstream_bwa_aligns(
    tmp_path, bwa_bin, capabilities, status, reason
):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    build = _install_build(bwa_bin, "bwa", capabilities, status)

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("bwa mem ")
    assert _native(result) == {}
    (warning,) = [w for w in result.warnings if w.code == "native_aligner_unusable"]
    assert reason in warning.message
    assert warning.details == {
        "binary": "wgse-bwa",
        "path": str(build),
        "aligner": "bwa",
    }


@pytest.mark.usefixtures("apple_silicon")
def test_a_broken_build_is_asked_once_per_process_until_replaced(tmp_path, bwa_bin):
    # #541 review: a hung or broken build was probed again on every run in a
    # long-lived process (the app), each time up to the 30 s timeout.
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    asked = tmp_path / "asked"
    broken = f"import sys\nopen({str(asked)!r}, 'a').write('x')\nsys.exit(1)\n"
    python_tool(bwa_bin, "wgse-bwa", broken)

    runs = [_align(reads, tmp_path / f"run{i}")[1] for i in range(2)]
    asked_before_replacing = asked.read_text(encoding="utf-8")
    python_tool(bwa_bin, "wgse-bwa", broken + "# a new build\n")
    _align(reads, tmp_path / "replaced")

    assert asked_before_replacing == "x"
    assert asked.read_text(encoding="utf-8") == "xx"
    for result in runs:
        assert [w.code for w in result.warnings] == ["native_aligner_unusable"]


@pytest.mark.usefixtures("apple_silicon")
def test_wgse_bwa_without_metal_aligns_on_the_cpu(tmp_path, bwa_bin):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_build(bwa_bin, "bwa", _capabilities("bwa", metal_available=False))

    bam, result = _align(reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa mem ")
    assert result.metrics["native_aligner_backend"] == "cpu"


# A comment per read that makes _short_reads' files fill 2 threads' 1G sorts.
_GENOME_SIZED = {"comment": 100_000}


def _needed(reads, sort_memory):
    """The pipeline's memory estimate with wgse-bwa's GPU backend."""
    return estimate_mapping_memory(
        reads.ref,
        "bwa",
        threads="2",
        memory=sort_memory,
        samblaster=False,
        reads=2 * 140,
        read_length=100,
        gpu_bytes=bwa_gpu_memory(reads.ref, 2 * 140),
    ).total


@pytest.mark.usefixtures("apple_silicon")
def test_realign_streams_into_wgse_bwa_and_a_resumed_run_still_names_it(
    tmp_path, bwa_bin
):
    genome = _short_reads_genome()[:6_000]
    (tmp_path / "old").mkdir()
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": genome})
    _copy_reference_index(fasta, fasta.read_bytes(), "bwa", bwa_index.INDEX_SUFFIXES)
    ref = str(fasta)
    source, _ = _old_alignment(tmp_path, genome)
    _install_build(bwa_bin, "bwa")
    outdir = tmp_path / "out"

    def realign_once():
        return _run_realign(source, ref, outdir)

    first = realign_once()
    bam = outdir / "x_aligned.bam"
    written = bam.stat().st_mtime_ns
    # #541 review: the resumed manifest names the build that aligned, not a
    # newer one installed since.
    _install_build(bwa_bin, "bwa", _capabilities("bwa", version="0.7.2"))
    resumed = realign_once()

    assert _mapper(str(bam)).startswith("wgse-bwa --backend auto mem ")
    assert " -p " in _mapper(str(bam))
    assert bam.stat().st_mtime_ns == written
    assert (
        _native(first)
        == _native(resumed)
        == {
            "native_aligner": "wgse-bwa",
            "native_aligner_version": "0.7.1",
            "native_aligner_source": "path",
            "native_aligner_backend": "metal",
        }
    )
    assert first.provenance.tools["wgse-bwa"] == "0.7.1"
    assert resumed.provenance.tools["wgse-bwa"] == "0.7.1"


# bwa-mem3 (#542): a fake that runs the real aligner whose records its
# --compat mode writes (bwa for --fast, whose own records differ). Linux's
# bwa-mem2 finds its SIMD build from its argv[0], so the aligner keeps its own
# name and the fake writes its command line into the @PG CL instead.
_FAKE_BWA_MEM3 = """\
import subprocess, sys

args = sys.argv[1:]
if args[:1] == ["capabilities"]:
    sys.stdout.write({capabilities!r})
    sys.exit(0)
if args[:1] == ["version"]:
    sys.exit(print("0.16.0"))
backend = args[:2] if args[:1] == ["--backend"] else []
mem, mode, *rest = args[len(backend):]
real = {real!r}["bwa-mem2" if mode == "--compat=bwa-mem2" else "bwa"]
command_line = " ".join([{name!r}, *backend, mem, mode])
aligner = subprocess.Popen([real, mem, *rest], stdout=subprocess.PIPE)
for line in aligner.stdout:
    if line.startswith(b"@PG"):
        line = line.replace(b"CL:" + real.encode(), b"CL:" + command_line.encode(), 1)
    sys.stdout.buffer.write(line)
sys.exit(aligner.wait())
"""


def _install_bwa_mem3(
    bindir, name="wgse-bwa-mem3", capabilities=None, mem2="bwa-mem2", real_bin=None
):
    """The fake; ``mem2`` names the real aligner for --compat=bwa-mem2 (bwa
    when the test's bwa-mem2 index can't be loaded), in ``real_bin`` (else
    ``bindir``)."""
    real_bin = real_bin or bindir
    real = {"bwa": str((real_bin / "bwa").resolve())}
    real["bwa-mem2"] = str((real_bin / mem2).resolve())
    source = _FAKE_BWA_MEM3.format(
        capabilities=capabilities or _capabilities("bwa-mem3"), real=real, name=name
    )
    return python_tool(bindir, name, source)


@pytest.fixture
def mem3_bin(request):
    return only_tools(request, "bwa", "bwa-mem2", "samtools")


@cache
def _short_reads_genome() -> str:
    """The deterministic 20 kb chr1 generated by ``_short_reads``."""
    rng = random.Random(7)
    return "".join(rng.choice("ACGT") for _ in range(20_000))


def _prepared_short_reads(
    work: Path,
    pairs: int = 120,
    duplicates: int = 20,
    comment: int = 0,
    *,
    index_bwa: bool = False,
    index_mem2: bool = False,
) -> Namespace:
    """Reuse immutable synthetic FASTQ pairs across tests while giving each
    test its own writable reference FASTA and requested real index copies."""
    samtools = shutil.which("samtools")
    if samtools is None or not cacheable_tool(samtools):
        reads = _short_reads(work, pairs=pairs, duplicates=duplicates, comment=comment)
        fasta = Path(reads.ref)
        content = fasta.read_bytes()
        if index_bwa:
            _copy_reference_index(fasta, content, "bwa", bwa_index.INDEX_SUFFIXES)
        if index_mem2:
            _copy_reference_index(fasta, content, "bwa-mem2", bwa_mem2.INDEX_SUFFIXES)
        return reads

    def build(root: Path) -> None:
        staging = root / "_build"
        if staging.exists():
            shutil.rmtree(staging)
        built = _short_reads(
            staging, pairs=pairs, duplicates=duplicates, comment=comment
        )
        shutil.move(built.ref, root / "ref.fa")
        shutil.move(built.ref + ".fai", root / "ref.fa.fai")
        shutil.move(built.r1, root / "reads_R1.fq")
        shutil.move(built.r2, root / "reads_R2.fq")
        shutil.rmtree(staging)

    key = f"short-reads:{pairs}:{duplicates}:{comment}".encode()
    names = ("ref.fa", "ref.fa.fai", "reads_R1.fq", "reads_R2.fq")
    prepared = prepared_files(key, str(Path(samtools).resolve()), names, build)
    ref_dir = work / "ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref = ref_dir / "ref.fa"
    copy_prepared(prepared / "ref.fa", ref)
    copy_prepared(prepared / "ref.fa.fai", ref_dir / "ref.fa.fai")
    if index_bwa or index_mem2:
        content = ref.read_bytes()
        if index_bwa:
            _copy_reference_index(ref, content, "bwa", bwa_index.INDEX_SUFFIXES)
        if index_mem2:
            _copy_reference_index(ref, content, "bwa-mem2", bwa_mem2.INDEX_SUFFIXES)
    return Namespace(
        genome=_short_reads_genome(),
        ref=str(ref),
        r1=str(prepared / "reads_R1.fq"),
        r2=str(prepared / "reads_R2.fq"),
    )


def _copy_bam(source_bam: str | Path, dest_dir: Path) -> str:
    """Copy a baseline BAM and its index into a test-local writable directory."""
    source = Path(source_bam)
    dest = dest_dir / source.name
    copy_prepared(source, dest)
    bai = Path(f"{source}.bai")
    if bai.is_file():
        copy_prepared(bai, Path(f"{dest}.bai"))
    return str(dest)


def _mem3_reads(tmp_path, **options):
    """Reads whose reference has bwa's index and bwa-mem2's, which bwa-mem3
    maps with."""
    return _prepared_short_reads(tmp_path, index_bwa=True, index_mem2=True, **options)


def _index_mem3_reference(ref: str) -> None:
    """Build the real indexes once; each test can delete or resize its copies."""
    fasta = Path(ref)
    content = fasta.read_bytes()
    for tool, suffixes in (
        ("bwa", bwa_index.INDEX_SUFFIXES),
        ("bwa-mem2", bwa_mem2.INDEX_SUFFIXES),
    ):
        _copy_reference_index(fasta, content, tool, suffixes)


def _copy_reference_index(
    fasta: Path, content: bytes, tool: str, suffixes: tuple[str, ...]
) -> None:
    executable = shutil.which(tool)
    if executable is None or not cacheable_tool(executable):
        _run_tool([tool, "index", str(fasta)])
        return

    def build(root: Path) -> None:
        cached_fasta = root / "ref.fa"
        cached_fasta.write_bytes(content)
        _run_tool([tool, "index", str(cached_fasta)])

    names = tuple("ref.fa" + suffix for suffix in suffixes)
    prepared = prepared_files(content, str(Path(executable).resolve()), names, build)
    for name, suffix in zip(names, suffixes, strict=True):
        copy_prepared(prepared / name, Path(f"{fasta}{suffix}"))


def _run_tool(argv):
    from wgsextract_cli.core.utils import run_command

    run_command(argv, capture_output=True)


def _bloat_0123(ref):
    """Make bwa-mem2's .0123 file a sparse 64 GiB (so bwa-mem2 can't load it)."""
    sparse_truncate(Path(ref + ".0123"), 64 * GIB)


def _mem3_needed(reads, engine, available_reads=2 * 140, **options):
    """The pipeline's memory estimate with ``engine`` (as _align runs it)."""
    return estimate_mapping_memory(
        reads.ref, engine, threads="2", samblaster=False, reads=available_reads,
        read_length=100, **{"memory": "1G", **options},
    ).total  # fmt: skip


def _mem3_realign_source(tmp_path):
    genome = _short_reads_genome()[:6_000]
    (tmp_path / "old").mkdir()
    ref = str(write_fasta(tmp_path / "ref.fa", {"chr1": genome}))
    _index_mem3_reference(ref)
    source, _ = _old_alignment(tmp_path, genome)
    return source, ref


def _install_wgse_bwa_mem2(bindir, version):
    """wgse-bwa-mem2 ``version``, writing bwa's records with bwa: the test's
    .0123 file is missing or too big for upstream bwa-mem2 to load."""
    capabilities = _capabilities("bwa-mem2", version=version, metal_available=False)
    _install_build(bindir, "bwa-mem2", capabilities, real="bwa")


# #672: on Linux, Bioconda's bwa-mem3 (its own Pixi environment, #591) stands
# in for bwa and bwa-mem2 with --compat, as wgse-bwa-mem3 does on Apple Silicon.
@pytest.fixture(params=["x86_64", "aarch64"])
def linux(request, monkeypatch, ram):
    """A Linux computer (x86-64 or ARM64) with 64 GiB of RAM."""
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Linux", machine=lambda: request.param),
    )
    ram(64 * GIB)


def _env_bwa_mem3(fake_pixi, mem3_bin, source=None):
    """Bioconda's bwa-mem3, faked, in the installed bwa-mem3 environment."""
    bindir = fake_pixi.env("bwa-mem3", locked=("bwa-mem3",)) / "bin"
    if source is None:
        return _install_bwa_mem3(bindir, name="bwa-mem3", real_bin=mem3_bin)
    return python_tool(bindir, "bwa-mem3", source)


_CRASHING_BWA_MEM3 = """\
import os, signal

os.kill(os.getpid(), signal.SIGSEGV)
"""


def _linux_wgse_bwa_mem3_capabilities(**overrides):
    """The Linux x86-64 wgse-bwa-mem3 package's capabilities (#674)."""
    document = {
        "version": "0.4.2",
        "metal_available": False,
        "metal_hardware_supported": False,
        "cuda_available": True,
        "cuda_hardware_supported": True,
        **overrides,
    }
    return _capabilities("bwa-mem3", **document)


@pytest.fixture
def glibc_2_44(monkeypatch):
    """The C library of the host where Bioconda's bwa-mem3 crashed (#727)."""
    monkeypatch.setattr(
        native_aligners.os,
        "confstr",
        lambda name: "glibc 2.44" if name == "CS_GNU_LIBC_VERSION" else None,
        raising=False,  # Windows' os has no confstr.
    )


# #674: wgse-minimap2 0.4.0 on Linux x86-64 runs long reads' gap fills on an
# NVIDIA GPU with --backend auto; sr, older builds and ARM64 stay on the CPU.
def _align_single(reads, out, *options):
    result = _run(
        "reads", "align", "--r1", reads.r1, "--ref", reads.ref, "--outdir", str(out),
        "--threads", "2", "--memory", "1G", "--aligner", "minimap2", *options,
    )  # fmt: skip
    (bam,) = out.glob("*_aligned.bam")
    return str(bam), result


def _minimap2_cuda(version="0.4.0", cuda_available=True):
    """The Linux x86-64 wgse-minimap2 package's capabilities on a CUDA machine
    (cuda_available is false while its GPU's memory is taken)."""
    return _capabilities(
        "minimap2",
        version=version,
        metal_available=False,
        metal_hardware_supported=False,
        cuda_available=cuda_available,
        cuda_hardware_supported=True,
    )


def _linux(monkeypatch, machine):
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Linux", machine=lambda: machine),
    )


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.skipif(HOST_IS_WINDOWS, reason="Mac packages are POSIX executables")
def test_packaged_bwa_yields_to_path_even_when_the_user_build_fails(
    tmp_path, monkeypatch, bwa_bin
):
    monkeypatch.setattr(native_aligners, "sys", Namespace(prefix=str(tmp_path)))
    package = tmp_path / "libexec" / "wgse-aligners"
    exe = _install_build(package, "bwa", real=str(bwa_bin / "bwa"))
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    assert native_aligners.installed_build("bwa").command == str(exe)
    bam, packaged = _align(reads, tmp_path / "packaged")
    assert packaged.metrics["native_aligner_source"] == "pixi"
    assert packaged.provenance.tools["wgse-bwa"] == "0.7.1"
    user = _install_build(bwa_bin, "bwa", _capabilities("bwa", version="0.7.2"))
    assert native_aligners.installed_build("bwa").path == str(user)
    _, selected = _align(reads, tmp_path / "selected")
    assert selected.provenance.tools["wgse-bwa"] == "0.7.2"
    assert selected.metrics["native_aligner_source"] == "path"
    _install_build(bwa_bin, "bwa", status=1)
    upstream, failed = _align(reads, tmp_path / "failed")
    assert not _native(failed)
    assert any(
        w.code == "native_aligner_unusable" and w.details["path"] == str(user)
        for w in failed.warnings
    )
    assert _samtools("view", bam) == _samtools("view", upstream)


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("tool", ["bwa", "bwa-mem3", "minimap2", "bwa-mem2"])
@pytest.mark.skipif(HOST_IS_WINDOWS, reason="Mac packages are POSIX executables")
def test_mac_package_selection(tmp_path, monkeypatch, bwa_bin, tool):
    monkeypatch.setattr(native_aligners, "sys", Namespace(prefix=str(tmp_path)))
    path = _install_build(tmp_path / "libexec" / "wgse-aligners", tool)
    selected = native_aligners.find_native_aligner(tool, "auto")
    if tool == "bwa-mem2":
        assert selected is None
    else:
        assert selected and selected.command == str(path)
    assert native_aligners.find_native_aligner(tool, "off") is None
    monkeypatch.setattr(native_aligners.platform, "machine", lambda: "x86_64")
    assert native_aligners.find_native_aligner(tool, "auto") is None


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.skipif(HOST_IS_WINDOWS, reason="Mac packages are POSIX executables")
@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("with_mem3", [False, True])
def test_auto_keeps_short_read_records_with_packaged_mac_aligners(
    tmp_path, monkeypatch, mem3_bin, ram, complete, with_mem3
):
    # The tiny reference fits both tested memory budgets; use the smaller one.
    ram(8 * GIB)
    monkeypatch.setattr(native_aligners, "sys", Namespace(prefix=str(tmp_path)))
    package = tmp_path / "libexec" / "wgse-aligners"
    _install_build(package, "bwa", real=str(mem3_bin / "bwa"))
    if with_mem3:
        _install_bwa_mem3(package, real_bin=mem3_bin)
    reads = _mem3_reads(tmp_path)
    if not complete:
        Path(reads.ref + ".0123").unlink()
    baseline, upstream = _align(reads, tmp_path / "off", "--native-aligners", "off")
    bam, automatic = _align(reads, tmp_path / "auto")
    expected = "bwa-mem2" if complete else "bwa"
    assert upstream.metrics["aligner"] == automatic.metrics["aligner"] == expected
    if with_mem3:
        assert automatic.metrics["bwa_mem3_mode"] == (
            "compat=bwa-mem2" if complete else "compat=bwa-mem"
        )
    else:
        assert automatic.metrics.get("native_aligner") == (
            None if complete else "wgse-bwa"
        )
    assert _samtools("view", bam) == _samtools("view", baseline)


@pytest.mark.usefixtures("apple_silicon", "mem3_bin")
@pytest.mark.skipif(HOST_IS_WINDOWS, reason="Mac packages are POSIX executables")
def test_auto_suggests_bwa_mem2_only_when_upstream_bwa_aligns(
    tmp_path, monkeypatch, caplog
):
    # #3012: bwa-mem2 is slower than wgse-bwa, and its index changes auto's records.
    monkeypatch.setattr(native_aligners, "sys", Namespace(prefix=str(tmp_path)))
    package = tmp_path / "libexec" / "wgse-aligners"
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    caplog.set_level("INFO")

    def suggested(setting):
        caplog.clear()
        assert short_read_aligner("auto", reads.ref, native_aligners=setting) == "bwa"
        return "bwa-mem2 would align this" in caplog.text

    assert suggested("auto")
    _install_build(package, "bwa")
    assert not suggested("auto")
    assert suggested("off")
    _install_build(package, "bwa", status=1)
    assert suggested("auto")


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.skipif(HOST_IS_WINDOWS, reason="Mac package executables")
def test_tools_list_shows_only_installed_mac_builds(tmp_path, monkeypatch, bwa_bin):
    import sys

    from wgsextract_cli.core import dependencies, tool_catalog
    from wgsextract_cli.core.dependency_checks import check_all_dependencies

    for module in (dependencies, tool_catalog):
        monkeypatch.setattr(
            module,
            "sys",
            Namespace(platform="darwin", prefix=str(tmp_path), modules=sys.modules),
        )
        monkeypatch.setattr(module, "platform", native_aligners.platform)

    def listed():
        names = [
            t
            for t in tool_catalog.optional_dependency_tools()
            if t in native_aligners.MAC_PACKAGES
        ]
        rows = check_all_dependencies([], names)["optional"]
        return {r["name"]: r["path"] for r in rows}

    assert not listed()
    package = tmp_path / "libexec" / "wgse-aligners"
    package.mkdir(parents=True)
    for folder in (package, bwa_bin):
        exe = python_tool(folder, "wgse-bwa", "print('wgse-bwa 0.14.2; BWA 0.7.19')")
        assert listed() == {"wgse-bwa": str(exe)}
        if folder == package:
            with monkeypatch.context() as patch:
                patch.setattr(native_aligners.platform, "machine", lambda: "x86_64")
                assert not listed()
                assert dependencies.get_tool_path("wgse-bwa") is None
