import gzip as gzip
import hashlib
import json as json
import logging as logging
import os as os
import platform as platform
import random as random
import re as re
import shutil as shutil
import subprocess
import sys as sys
from pathlib import Path as Path
from typing import NamedTuple as NamedTuple

import pytest as pytest

from tests.consent_worker import read_worker_access, recorded_worker
from tests.disk_volumes import GIB as GIB
from tests.disk_volumes import Volumes as Volumes
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.parabricks import FakeParabricks as FakeParabricks
from tests.htslib_helpers import needs_tools as needs_tools
from tests.htslib_helpers import sam_to_bam as sam_to_bam
from tests.htslib_helpers import write_fasta as write_fasta
from tests.prepared_data import sparse_truncate as sparse_truncate
from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from wgsextract_cli.api.reads import ReadsRealignParams as ReadsRealignParams
from wgsextract_cli.api.reads import realign as realign_api
from wgsextract_cli.commands import realign as realign
from wgsextract_cli.commands.alignment import short_reads
from wgsextract_cli.commands.realign import RealignJob as RealignJob
from wgsextract_cli.commands.realignment import long_reads as realign_long_reads
from wgsextract_cli.commands.realignment import preparation as realign_preparation
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.core import parabricks as parabricks
from wgsextract_cli.core.alignment.cram_staging import cram_version as cram_version
from wgsextract_cli.core.alignment.memory import MappingMemory as MappingMemory
from wgsextract_cli.core.alignment.read_counts import AlignmentSample as AlignmentSample
from wgsextract_cli.core.alignment.read_counts import UnpairedSample as UnpairedSample
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.config import settings as settings
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.utils import WGSExtractError as WGSExtractError
from wgsextract_cli.core.utils import run_command as run_command

FRAG = 300
_OLD_ALIGNMENT_CACHE: dict[tuple[bytes, int], tuple[bytes, bytes]] = {}


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)


def _args(source, **overrides):
    values = {
        "input": source,
        "threads": 2,
        "memory": "100M",
        "no_preflight": True,
        "platform": "illumina",
    }
    values.update(overrides)
    return ReadsRealignParams(**values)


def _view(*args: str) -> str:
    return run_command(["samtools", *args], capture_output=True).stdout


def _old_alignment(tmp_path: Path, genome: str, pairs: int = 150) -> tuple[str, int]:
    """A coordinate-sorted, indexed BAM of FR pairs on the genome under its old
    contig name ``old1``, with pair p0 duplicated as ``dup``."""
    dest = tmp_path / "old" / "x.bam"
    key = (hashlib.sha256(genome.encode("ascii")).digest(), pairs)
    cached = _OLD_ALIGNMENT_CACHE.get(key)
    if cached is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        bam_bytes, bai_bytes = cached
        dest.write_bytes(bam_bytes)
        Path(f"{dest}.bai").write_bytes(bai_bytes)
        return str(dest), pairs + 1
    rng = random.Random(11)
    starts = rng.sample(range(len(genome) - FRAG), pairs)
    names = [f"p{i}" for i in range(pairs)] + ["dup"]
    starts.append(starts[0])
    qual = "I" * 100
    lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:old1\tLN:{len(genome)}",
        "@RG\tID:old\tSM:OldName",
    ]
    for name, start in zip(names, starts, strict=True):
        mate = start + FRAG - 100
        lines += [
            f"{name}\t99\told1\t{start + 1}\t60\t100M\t=\t{mate + 1}\t{FRAG}\t"
            f"{genome[start : start + 100]}\t{qual}\tRG:Z:old",
            f"{name}\t147\told1\t{mate + 1}\t60\t100M\t=\t{start + 1}\t{-FRAG}\t"
            f"{genome[mate : mate + 100]}\t{qual}\tRG:Z:old",
        ]
    built = sam_to_bam(lines, dest)
    _OLD_ALIGNMENT_CACHE[key] = (
        Path(built).read_bytes(),
        Path(f"{built}.bai").read_bytes(),
    )
    return built, pairs + 1


@pytest.fixture
def genome_and_ref(tmp_path):
    return _write_realign_reference(tmp_path)


def _write_realign_reference(tmp_path: Path) -> tuple[str, str]:
    rng = random.Random(5)
    genome = "".join(rng.choice("ACGT") for _ in range(6_000))
    (tmp_path / "old").mkdir()
    (tmp_path / "new").mkdir()
    ref = write_fasta(tmp_path / "new" / "ref.fa", {"chr1": genome})
    return genome, str(ref)


@needs_tools("bwa", "samtools")
def test_realign_bam_to_new_reference(tmp_path, genome_and_ref):
    genome, ref = genome_and_ref
    source, pairs = _old_alignment(tmp_path, genome)
    outdir = tmp_path / "out"

    events = []
    with bound(progress=events.append):
        realign.run(
            _args(source, ref=ref, outdir=str(outdir), sample="Ann", no_preflight=False)
        )

    out = outdir / "x_aligned.bam"
    assert (outdir / "x_aligned.bam.bai").is_file()
    # #2001: the mapper already indexed this BAM; recording it must not
    # tell clients that indexing is only starting now.
    assert [event.step_status for event in events if event.step == "index"] == [
        "succeeded"
    ]
    header = _view("view", "-H", str(out))
    assert "SO:coordinate" in header
    assert f"@SQ\tSN:chr1\tLN:{len(genome)}" in header and "old1" not in header
    assert "\tSM:Ann\t" in header and "OldName" not in header
    reads = [r.split("\t") for r in _view("view", str(out)).splitlines()]
    assert len(reads) == 2 * pairs
    assert {r[2] for r in reads} == {"chr1"}
    positions = [int(r[3]) for r in reads]
    assert positions == sorted(positions)
    # p0 and dup are the same fragment: one of the two pairs is flagged.
    dups = [r[0] for r in reads if int(r[1]) & 0x400]
    assert len(dups) == 2 and len(set(dups)) == 1 and dups[0] in {"p0", "dup"}
    # The extracted FASTQs are removed once the alignment is done.
    assert sorted(p.name for p in outdir.iterdir() if p.name[0] != ".") == [
        "x_aligned.bam",
        "x_aligned.bam.bai",
        "x_aligned.bam.steps.json",
    ]

    # Platform auto-detection must select the same path as an explicit platform.
    auto_outdir = tmp_path / "auto"
    realign.run(
        _args(source, ref=ref, outdir=str(auto_outdir), sample="Ann", platform=None)
    )
    assert _view("view", str(auto_outdir / out.name)) == _view("view", str(out))


@needs_tools("bwa", "samtools")
def test_realign_aligns_an_unaligned_bam(tmp_path, genome_and_ref):
    """A uBAM has no alignment to undo: realign extracts its reads and maps
    them, given the reference it can't read from the uBAM's header."""
    from tests.cli_helpers import run_wgsextract

    genome, ref = genome_and_ref
    source, pairs = _old_alignment(tmp_path, genome)
    ubam_dir = tmp_path / "ubam"
    run_wgsextract("bam", "to-ubam", "--input", source, "--outdir", str(ubam_dir))
    ubam = ubam_dir / "x_unaligned.bam"
    assert "@SQ" not in _view("view", "-H", str(ubam))
    outdir = tmp_path / "out"
    # Nothing in it names a reference; a library default would be a guess.
    with pytest.raises(WGSExtractError, match="pass --ref"):
        realign.run(_args(str(ubam), outdir=str(outdir)))

    realign.run(_args(str(ubam), ref=ref, outdir=str(outdir)))

    out = outdir / "x_unaligned_aligned.bam"
    assert f"@SQ\tSN:chr1\tLN:{len(genome)}" in _view("view", "-H", str(out))
    reads = [r.split("\t") for r in _view("view", str(out)).splitlines()]
    assert len(reads) == 2 * pairs
    assert {r[2] for r in reads} == {"chr1"}


@needs_tools("bwa", "samtools")
def test_691_switching_profile_rewrites_cached_realign_output(tmp_path, genome_and_ref):
    genome, ref = genome_and_ref
    source, pairs = _old_alignment(tmp_path, genome)
    outdir = tmp_path / "out"
    output = outdir / "x_aligned.cram"
    for profile, version in (
        ("archive", (3, 1)),
        ("fast", (3, 1)),
        ("calling", (3, 0)),
    ):
        result = realign_api(
            _args(
                source,
                ref=ref,
                outdir=outdir,
                output_profile=profile,
                native_aligners="off",
                aligner="bwa",
            )
        )
        assert result.metrics["output_profile"] == profile
        assert cram_version(str(output)) == version
        assert int(_view("view", "-T", ref, "-c", str(output))) == 2 * pairs
        if profile == "fast":
            # contract: #1130 uses the fast encoder even when replacing a 3.1 CRAM.
            header = _view("view", "-H", "-T", ref, str(output))
            assert "--output-fmt-option version=3.1 --output-fmt-option fast" in header
    mtime = output.stat().st_mtime_ns
    result = realign_api(
        _args(
            source,
            ref=ref,
            outdir=outdir,
            output_profile="calling",
            native_aligners="off",
            aligner="bwa",
        )
    )
    assert result.metrics["output_profile"] == "calling"
    assert output.stat().st_mtime_ns == mtime


@needs_tools("bwa", "samtools")
def test_realign_cram_decoded_with_library_reference_and_fastqs_kept(
    tmp_path, genome_and_ref, monkeypatch
):
    genome, ref = genome_and_ref
    bam, pairs = _old_alignment(tmp_path, genome)
    # The CRAM's own reference is gone from where it was encoded: decoding
    # needs the library's copy, found by its sequence dictionary.
    encoded_with = write_fasta(tmp_path / "old" / "old.fa", {"old1": genome})
    cram = tmp_path / "old" / "x.cram"
    run_command(
        ["samtools", "view", "-C", "-T", str(encoded_with), "-o", str(cram), bam]
    )
    run_command(["samtools", "index", str(cram)])
    for path in tmp_path.joinpath("old").glob("old.fa*"):
        path.unlink()
    Path(bam).unlink()
    library = tmp_path / "lib"
    (library / "genomes").mkdir(parents=True)
    source = write_fasta(library / "genomes" / "old.fa", {"old1": genome})
    monkeypatch.setitem(settings, "reference_library", str(library))
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(source.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[source])
    params = {
        "input": str(cram),
        "ref": str(ref),
        "outdir": str(cram.parent),
        "keep_fastq": True,
        "threads": 2,
        "memory": "100M",
        "platform": "illumina",
        "aligner": "bwa",
        "native_aligners": "off",
        "no_preflight": True,
    }
    route = "/ops/reads/realign"
    with (
        scoped_config(config),
        _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client,
    ):
        status, refused = client.request("POST", route, params)
        assert (status, refused["error"]["code"]) == (409, "file_online_only"), refused
        review = refused["online_only"]
        assert review["files"] == [source.name]
        assert not trace.exists()
        status, job = client.request(
            "POST",
            f"{route}?wait=45&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
    read_worker_access(trace).assert_disclosed(
        paths=[source.parent / name for name in review["files"]]
    )
    assert status == 200 and job["status"] == "succeeded", job

    out = tmp_path / "old" / "x_aligned.bam"
    assert len(_view("view", str(out)).splitlines()) == 2 * pairs
    for mate in ("R1", "R2"):
        with gzip.open(
            tmp_path / "old" / f"x_{mate}.fastq.gz", "rt", encoding="utf-8"
        ) as f:
            assert sum(1 for _ in f) == 4 * pairs


def test_realign_requires_existing_input(tmp_path):
    with pytest.raises(WGSExtractError, match="--input <BAM|CRAM> is required"):
        _args(None, input=None)
    with pytest.raises(WGSExtractError, match="--input"):
        realign.run(_args(tmp_path / "missing.bam"))


def test_cram_input_ref_must_exist(tmp_path):
    with pytest.raises(WGSExtractError, match="--input-ref"):
        realign._input_cram_reference(
            RealignJob(input="in.cram", input_ref=str(tmp_path / "gone.fa"))
        )
    (tmp_path / "old.fa").write_text(">c\nA\n", encoding="utf-8")
    opt = realign._input_cram_reference(
        RealignJob(input="in.CRAM", input_ref=str(tmp_path / "old.fa"))
    )
    assert opt == ["-T", str(tmp_path / "old.fa")]


def test_existing_fastqs_need_both_mates_and_prefer_the_input_dir(tmp_path):
    bam_dir, outdir = tmp_path / "bam", tmp_path / "out"
    bam_dir.mkdir()
    outdir.mkdir()
    source = bam_dir / "x.bam"
    source.write_bytes(b"")
    (bam_dir / "x_R1.fastq.gz").write_bytes(b"")
    assert realign._find_existing_fastqs(str(source), str(outdir)) is None

    for name in ("x_1.fq.gz", "x_2.fq.gz"):
        (outdir / name).write_bytes(b"")
    assert realign._find_existing_fastqs(str(source), str(outdir)) == (
        str(outdir / "x_1.fq.gz"),
        str(outdir / "x_2.fq.gz"),
    )

    for name in ("x.r1.fq.gz", "x.r2.fq.gz"):
        (bam_dir / name).write_bytes(b"")
    assert realign._find_existing_fastqs(str(source), str(outdir)) == (
        str(bam_dir / "x.r1.fq.gz"),
        str(bam_dir / "x.r2.fq.gz"),
    )


def _write_alignment(args):
    """What a finished alignment leaves: the BAM and its index."""
    outdir = args.outdir or str(Path(args.input).parent)
    out = realign.align_cmd.aligned_output_path(outdir, args.r1, args.r2, args.format)
    Path(out).write_text("aligned", encoding="utf-8")
    Path(out + ".bai").write_text("index", encoding="utf-8")


def _visible(directory):
    """A directory's files, less the step journal and hidden lock files."""
    return [
        p
        for p in Path(directory).iterdir()
        if not p.name.startswith(".") and not p.name.endswith(".steps.json")
    ]


def _published(staged):
    path = Path(staged)
    match = re.fullmatch(r"\.(.+)\.[0-9a-f]{32}\.partial(.*)", path.name)
    return str(path.with_name(match[1] + match[2])) if match else staged


class _Fakes:
    """Stand-ins for extraction and alignment that record what realign asked."""

    def __init__(self, monkeypatch):
        self.extracted = []
        self.aligned = []
        self.streamed = []
        self.align_error = None
        monkeypatch.setattr(
            realign_long_reads, "verify_dependencies", lambda _tools: None
        )
        monkeypatch.setattr(realign_steps, "verify_dependencies", lambda _tools: None)
        monkeypatch.setattr(realign_steps, "log_dependency_info", lambda _tools: None)
        monkeypatch.setattr(realign_steps, "alignments_to_fastq", self.extract)
        monkeypatch.setattr(realign.align_cmd, "run", self.align)
        monkeypatch.setattr(realign.align_cmd, "align_bwa", self.stream)
        monkeypatch.setattr(
            realign_steps,
            "alignment_sample",
            lambda *_a, **_k: AlignmentSample(100, 400),
        )
        monkeypatch.setattr(
            realign_preparation,
            "unpaired_sample",
            lambda *_a, **_k: UnpairedSample(2, 0, None),
        )
        monkeypatch.setattr(short_reads, "available_memory", lambda: 1024**4)
        monkeypatch.setattr(realign_steps, "available_memory", lambda: 1024**4)

    def extract(self, _input, r1, r2, **_kwargs):
        # Extraction writes staged copies; record the FASTQs they become.
        self.extracted.append(tuple(map(_published, (r1, r2))))
        for path in (r1, r2):
            Path(path).write_text("@r\nA\n+\nI\n", encoding="utf-8")

    def align(self, args, *, before_write=None):
        if before_write is not None:
            before_write()
        self.aligned.append((args.r1, args.r2))
        if self.align_error:
            raise self.align_error
        _write_alignment(args)

    def stream(self, args, **kwargs):
        kwargs.pop("before_write")()
        self.streamed.append(kwargs)
        self.align(args)


_DISK = re.compile(r"Host requirement: this realign run needs (<0\.1|~[\d.]+) GiB disk")


def _disk_needs(caplog) -> list[float]:
    """The GiB of disk each host requirement line asks for (0 for <0.1)."""
    found = [_DISK.search(r.getMessage()) for r in caplog.records]
    return [0.0 if m[1] == "<0.1" else float(m[1][1:]) for m in found if m]


def _preflight_gib(caplog, kind: str) -> float:
    """The first estimate of a "Preflight memory"/"Preflight disk" report line."""
    line = next(
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(f"Preflight {kind}")
    )
    return float(line.split()[3])


class _DiskUsage(NamedTuple):
    total: int
    used: int
    free: int


@pytest.fixture
def roomy_disk(monkeypatch):
    """A disk with room for any estimate, so the pre-flight check passes."""
    roomy = _DiskUsage(2**60, 0, 2**60)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: roomy)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "x.bam"
    path.write_bytes(b"data")
    return path


# --- resuming after a crash ---------------------------------------------------


def _dying_tools(tmp_path: Path, log: Path) -> Path:
    """PATH shims for the aligner, samtools and sambamba that log each call's
    subcommand and, when it matches the pattern in ``tmp_path/die``, SIGKILL
    the wgsextract run's process group and their own mid-call, as an OOM kill
    or power cut would (or send it ``tmp_path/signal``, such as INT for a
    Ctrl-C)."""
    import shutil
    import stat

    shims = tmp_path / "shims"
    shims.mkdir()
    for tool in ("bwa", "samtools", "sambamba"):
        real = shutil.which(tool)
        if real is None:
            continue
        script = shims / tool
        # Match tests/fakes/fast_collate.py: rewrite `samtools collate -@ N`
        # to `-@ 0` when invoking the real binary (byte-identical uncompressed
        # BAM without htslib's 64-bucket thread-pool churn on tiny test BAMs).
        collate_rewrite = (
            'if [ "$1" = "collate" ]; then\n'
            '  args=(); prev=""\n'
            '  for a in "$@"; do\n'
            '    if [ "$prev" = "-@" ]; then args+=("0"); else args+=("$a"); fi\n'
            '    prev="$a"\n'
            "  done\n"
            '  set -- "${args[@]}"\n'
            "fi\n"
            if tool == "samtools"
            else ""
        )
        script.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "{tool} $1" >> "{log}"\n'
            + collate_rewrite
            + f'die="$(cat "{tmp_path}/die" 2>/dev/null)"\n'
            f'if [ -n "$die" ] && [[ "{tool} $1" =~ ^($die)$ ]]; then\n'
            f'  rm -f "{tmp_path}/die"\n'
            # Half an output stream, then the crash. A tool writing -o FILE
            # (sort) is left as a crash while writing would leave it: half
            # the file and no index yet.
            '  out=""; prev=""\n'
            '  for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done\n'
            '  if [ -n "$out" ]; then\n'
            f'    "{real}" "$@"\n'
            '    file="${out%%##idx##*}"\n'
            '    [[ "$out" == *"##idx##"* ]] && rm -f "${out#*##idx##}"\n'
            '    head -c $(( $(wc -c < "$file") / 2 )) "$file" > "$file.cut"\n'
            '    mv "$file.cut" "$file"\n'
            "  else\n"
            f'    "{real}" "$@" | head -c 4096\n'
            "  fi\n"
            f'  sig="$(cat "{tmp_path}/signal" 2>/dev/null || echo 9)"\n'
            f'  kill -"$sig" -- "-$(cat "{tmp_path}/run.pid")"\n'
            "  kill -9 0\n"
            "fi\n"
            f'exec "{real}" "$@"\n',
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return shims


def _unshimmed_version_seeds(shims: Path) -> dict[str, str]:
    """Return ``{tool: full_banner}`` for real binaries not overridden by ``shims``."""
    from tests.tool_version_cache import cached_tool_version

    shimmed_names = {p.name for p in shims.iterdir()} if shims.is_dir() else set()
    seeds: dict[str, str] = {}
    for tool in ("bwa-mem2", "samblaster"):
        if tool in shimmed_names:
            continue
        banner = cached_tool_version(tool, full_banner=True)
        if banner and not banner.startswith("Error:"):
            seeds[tool] = banner
    return seeds


def _realign_cli(
    argv: list[str],
    shims: Path,
    die: str | None = None,
    signal: str = "9",
    available_memory: int | None = None,
    effective_uid: int | None = None,
) -> subprocess.CompletedProcess[str]:
    import os
    import sys

    if die:
        (shims.parent / "die").write_text(die + "\n", encoding="utf-8")
        (shims.parent / "signal").write_text(signal + "\n", encoding="utf-8")
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}"}
    seeds = _unshimmed_version_seeds(shims)
    setup = "import runpy\n"
    if seeds:
        # Config loading calls clear_tool_caches(), so wrap get_tool_version for
        # unshimmed binaries already probed in this worker.
        setup += (
            "from wgsextract_cli.core import dependency_checks as _dc\n"
            f"_seeds = {seeds!r}\n"
            "_real_gtv = _dc.get_tool_version\n"
            "def _seeded_gtv(tool, *, full_banner=False):\n"
            "    if tool in _seeds:\n"
            "        v = _seeds[tool]\n"
            "        return v if full_banner else v.partition('\\n')[0]\n"
            "    return _real_gtv(tool, full_banner=full_banner)\n"
            "_dc.get_tool_version = _seeded_gtv\n"
        )
    if available_memory is not None:
        setup += (
            "import psutil\n"
            "memory = psutil.virtual_memory()\n"
            f"psutil.virtual_memory = lambda: memory._replace(available={available_memory})\n"
        )
    if effective_uid is not None:
        # OS boundary: simulate a foreign owner without privileged chown.
        setup += f"import os\nos.geteuid = lambda: {effective_uid}\n"
    command = [
        sys.executable,
        "-c",
        setup + "runpy.run_module('wgsextract_cli.main', run_name='__main__')\n",
    ]
    with subprocess.Popen(
        [*command, "reads", "realign", *argv],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=True,  # its own process group, for the shim to kill
    ) as run:
        (shims.parent / "run.pid").write_text(str(run.pid), encoding="utf-8")
        stdout, stderr = run.communicate()
    return subprocess.CompletedProcess(run.args, run.returncode, stdout, stderr)


def _records(bam: Path | str) -> tuple[list[str], str]:
    header = [h for h in _view("view", "-H", str(bam)).splitlines() if h[:3] != "@PG"]
    return header, _view("view", str(bam))
