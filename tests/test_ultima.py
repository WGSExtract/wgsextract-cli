"""Ultima Genomics reads: detection, flow-tag orientation and the tooling chosen."""

import dataclasses
import os
import platform
import subprocess
import sys
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api._specs.call_variants import VcfDeepvariantParams
from wgsextract_cli.commands.alignment import backends
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.commands.reads import align
from wgsextract_cli.commands.reads._ubam import read_group_from_name
from wgsextract_cli.commands.reads.align import AlignJob
from wgsextract_cli.core import native_support, paths, ultima
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_RG = "@RG\tID:Z0138\tFO:TGCATGCA\tPL:ULTIMA\tSM:HG008\tmc:20\ttp:reference"
_SEQ = "ACGTTGCAAC"


@pytest.fixture(autouse=True)
def _fast_ultima_probes(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    install_session_probe_cache(monkeypatch, tmp_path_factory)


@pytest.fixture
def x64_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


@pytest.mark.usefixtures("x64_policy")
def test_flow_markduplicates_windows_argv_uses_native_local_paths(monkeypatch):
    from wgsextract_cli.commands.alignment import output as alignment_output

    commands = []
    monkeypatch.setattr(paths, "sys", Namespace(platform="win32"))
    monkeypatch.setattr(backends, "get_tool_path", lambda _: "gatk")
    monkeypatch.setattr(backends, "run_pipeline", lambda *_a, **_k: None)
    monkeypatch.setattr(backends, "has_bgzf_eof", lambda _: True)
    for module in (backends, alignment_output):
        monkeypatch.setattr(module, "run_command", lambda cmd: commands.append(cmd))
    monkeypatch.setattr(alignment_output, "run_sam_index", lambda *_a, **_k: None)
    setup = align._AlignSetup(
        "1", "256M", "R:/Results", "R:/ref.fa", "sample", "reads.fq"
    )
    align._sort_and_mark_ultima(
        [["bwa"]], "R:/Results/calls.bam", setup, "BAM", "R:/Sort temp"
    )
    command = commands[0]
    for flag, expected in {
        "-I": r"R:\Sort temp\sorted.bam",
        "-O": r"R:\Results\calls.bam",
        "-M": r"R:\Results\sample_duplicate_metrics.txt",
        "--TMP_DIR": r"R:\Sort temp",
    }.items():
        assert command[command.index(flag) + 1] == expected


@pytest.fixture
def mark_flow_cram(tmp_path, monkeypatch):
    """Sort and flow-mark a few Ultima duplicates into out/s_aligned.{cram,bam}."""
    from tests.htslib_helpers import write_fasta
    from wgsextract_cli.core import gatk_engines
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    monkeypatch.setattr(backends, "require_native_tool", lambda _: None)
    monkeypatch.setattr(gatk_engines, "resolve_gatk_tool", lambda: ("gatk", False))
    genome = _GENOME * 4
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": genome})
    records = [
        f"r{i}\t{16 * (i % 2)}\tchr1\t{start + 1}\t60\t100M\t*\t0\t0"
        f"\t{genome[start : start + 100]}\t{chr(53 + i % 9) * 100}"
        f"\ttp:B:c,{','.join(['1', '-1'] * 50)}\tt0:Z:{'5' * 100}\ttm:Z:A\tRG:Z:Z0138"
        for i in range(80)
        for start in [i // 4 * 10]
    ]
    sam = tmp_path / "aligned.sam"
    sam.write_text(
        "\n".join([f"@SQ\tSN:chr1\tLN:{len(genome)}", _RG, *records]) + "\n",
        encoding="utf-8",
    )
    outdir, work = tmp_path / "out", tmp_path / "work"
    outdir.mkdir(exist_ok=True)
    work.mkdir()
    setup = align._AlignSetup("2", "16M", str(outdir), str(ref), "s", "reads.fq")

    def run(
        *, atomic: bool, fmt: str = "CRAM", before_replace=None, finalize=None
    ) -> Path:
        out = outdir / f"s_aligned.{fmt.lower()}"
        with atomic_output_mode(atomic):
            align._sort_and_mark_ultima(
                [["cat", sam]],
                str(out),
                setup,
                fmt,
                str(work),
                before_replace=before_replace,
                finalize=finalize,
            )
        return out

    return run


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/fd")
@needs_tools("gatk", "samtools")
def test_1125_streamed_flow_duplicates_match_the_marked_bam_path(
    tmp_path, monkeypatch, mark_flow_cram
):
    def decoded(out: Path) -> tuple[list[str], list[str], list[str], list[str]]:
        def view(*args: object) -> list[str]:
            command = ["samtools", "view", "-T", tmp_path / "ref.fa", *args]
            return subprocess.run(
                command, capture_output=True, check=True, text=True
            ).stdout.splitlines()

        metrics = (out.parent / "s_duplicate_metrics.txt").read_text(encoding="utf-8")
        return (
            [line for line in view("-H", out) if not line.startswith("@PG")],
            view(out),
            view(out, "chr1:150-160"),
            [line for line in metrics.splitlines() if not line.startswith("#")],
        )

    marked = tmp_path / "work" / "marked.bam"
    streamed = decoded(mark_flow_cram(atomic=True))
    assert not marked.exists()
    monkeypatch.setattr(backends, "can_write_to_stdin_pipe", lambda: False)
    assert decoded(mark_flow_cram(atomic=True)) == streamed
    assert marked.exists()
    flags = [int(line.split("\t")[1]) for line in streamed[1]]
    assert len(flags) == 80 and any(flag & 1024 for flag in flags)


_FAKE_GATK = """\
import subprocess, sys
args = sys.argv[1:]
source, out, metrics = (args[args.index(flag) + 1] for flag in ("-I", "-O", "-M"))
with open(metrics, "w") as stream:
    stream.write("new metrics")
data = subprocess.run(["samtools", "view", "-b", source], stdout=-1, check=True).stdout
blocks = []
while data:
    size = int.from_bytes(data[16:18], "little") + 1
    blocks.append(data[:size])
    data = data[size:]
with open(out, "wb") as stream:
    stream.write(b"".join(blocks[: len(blocks) - {dropped_blocks}]))
print("Tool returned:\\n0")
sys.exit({code})
"""


@pytest.fixture
def fake_gatk(tmp_path, monkeypatch):
    """Install a GATK that writes metrics and unmarked reads, then exits."""

    def install(*, code: int = 0, dropped_blocks: int = 0) -> None:
        fake = tmp_path / "bin" / "gatk"
        fake.parent.mkdir()
        script = _FAKE_GATK.format(code=code, dropped_blocks=dropped_blocks)
        fake.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(fake.parent), prepend=os.pathsep)
        monkeypatch.setattr(backends, "get_tool_path", lambda _: str(fake))

    return install


@pytest.fixture
def previous_flow_outputs(tmp_path) -> dict[Path, bytes]:
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    previous = {
        out / "s_aligned.cram": b"previous CRAM",
        out / "s_aligned.cram.crai": b"previous index",
        out / "s_duplicate_metrics.txt": b"previous metrics",
    }
    for path, content in previous.items():
        path.write_bytes(content)
    return previous


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/fd")
@needs_tools("samtools")
@pytest.mark.parametrize("atomic", [True, False])
@pytest.mark.parametrize(
    ("gatk", "break_encoder", "failed"),
    [
        ({"code": 3}, False, r"gatk MarkDuplicates \(exit 3\)"),
        ({}, True, "samtools view"),
        # GATK succeeds, but its BAM ends early between two BGZF blocks.
        ({"dropped_blocks": 2}, False, "EOF marker is absent"),
    ],
    ids=["gatk-fails", "encoder-fails", "reads-missing"],
)
def test_1125_failed_flow_stream_publishes_nothing(
    monkeypatch,
    mark_flow_cram,
    fake_gatk,
    previous_flow_outputs,
    atomic,
    gatk,
    break_encoder,
    failed,
):
    fake_gatk(**gatk)
    if break_encoder:
        monkeypatch.setattr(
            backends, "output_profile_options", lambda _: ["--output-fmt-option", "x=y"]
        )
    with pytest.raises(WGSExtractError, match=failed):
        mark_flow_cram(atomic=atomic)
    outdir = next(iter(previous_flow_outputs)).parent
    assert {path: path.read_bytes() for path in outdir.iterdir()} == (
        previous_flow_outputs if atomic else {}
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the fake GATK is a script")
@needs_tools("samtools")
@pytest.mark.parametrize("atomic", [True, False])
@pytest.mark.parametrize("is_rgatk", [True, False], ids=["rgatk", "no-stdin-pipe"])
def test_3099_marked_bam_cut_short_publishes_nothing(
    tmp_path,
    monkeypatch,
    mark_flow_cram,
    fake_gatk,
    previous_flow_outputs,
    is_rgatk,
    atomic,
):
    """The temporary BAM ends early between two BGZF blocks, but GATK succeeds."""
    from wgsextract_cli.core import gatk_engines

    fake_gatk(dropped_blocks=2)
    monkeypatch.setattr(gatk_engines, "resolve_gatk_tool", lambda: ("gatk", is_rgatk))
    monkeypatch.setattr(backends, "can_write_to_stdin_pipe", lambda: is_rgatk)
    with pytest.raises(WGSExtractError, match="EOF marker is absent"):
        mark_flow_cram(atomic=atomic)
    assert (tmp_path / "work" / "marked.bam").exists()
    outdir = next(iter(previous_flow_outputs)).parent
    assert {path: path.read_bytes() for path in outdir.iterdir()} == (
        previous_flow_outputs if atomic else {}
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the fake GATK is a script")
@needs_tools("samtools")
@pytest.mark.parametrize("atomic", [True, False])
@pytest.mark.parametrize("dropped_blocks", [2, 0])
def test_3099_bam_output_cut_short_publishes_nothing(
    tmp_path, mark_flow_cram, fake_gatk, dropped_blocks, atomic
):
    """GATK writes the output BAM itself; samtools index only warns if it's cut."""
    fake_gatk(dropped_blocks=dropped_blocks)
    outdir = tmp_path / "out"
    previous = {
        outdir / "s_aligned.bam": b"previous BAM",
        outdir / "s_aligned.bam.bai": b"previous index",
        outdir / "s_duplicate_metrics.txt": b"previous metrics",
    }
    for path, content in previous.items():
        path.write_bytes(content)
    if dropped_blocks:
        with pytest.raises(WGSExtractError, match="end-of-file block"):
            mark_flow_cram(atomic=atomic, fmt="BAM")
        assert {path: path.read_bytes() for path in outdir.iterdir()} == (
            previous if atomic else {}
        )
    else:
        mark_flow_cram(atomic=atomic, fmt="BAM")
        assert all(path.read_bytes() != old for path, old in previous.items())


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no /dev/fd")
@needs_tools("samtools")
@pytest.mark.parametrize("fail_on", [None, "s_aligned.cram", "s_duplicate_metrics.txt"])
def test_1125_flow_cram_and_metrics_are_published_together(
    monkeypatch, mark_flow_cram, fake_gatk, previous_flow_outputs, fail_on
):
    """An interrupted rename leaves the previous CRAM, index and metrics."""
    fake_gatk()

    def interrupt(rename):
        def renamed(source, target):
            result = rename(source, target)
            if (
                Path(target).name == fail_on
                and Path(target).read_bytes() != (previous_flow_outputs[Path(target)])
            ):
                raise KeyboardInterrupt
            return result

        return renamed

    monkeypatch.setattr(os, "replace", interrupt(os.replace))
    monkeypatch.setattr(Path, "replace", interrupt(Path.replace))
    with pytest.raises(KeyboardInterrupt) if fail_on else nullcontext():
        mark_flow_cram(atomic=True)
    contents = {path: path.read_bytes() for path in previous_flow_outputs}
    if fail_on:
        assert contents == previous_flow_outputs
    else:
        cram, _, metrics = contents
        assert contents[cram].startswith(b"CRAM")
        assert contents[metrics] == b"new metrics"


def _record(flag: int, name: str = "038266_1-Z0138-0510185343") -> str:
    return (
        f"{name}\t{flag}\tchr1\t11\t60\t10M\t*\t0\t0\t{_SEQ}\tABCDEFGHIJ"
        "\ttp:B:c,1,0,-1,0,0,0,0,0,1,2\tt0:Z:0123456789\ttm:Z:A\tRG:Z:Z0138"
    )


def _tag(record: str, name: str) -> str:
    return next(f for f in record.split("\t") if f.startswith(name + ":"))


def test_reverse_strand_flow_tags_are_reversed():
    flipper = ultima.FlowTagFlipper()
    flipped = flipper.flip((_record(16) + "\n").encode()).decode()
    assert _tag(flipped, "tp") == "tp:B:c,2,1,0,0,0,0,0,-1,0,1"
    assert _tag(flipped, "t0") == "t0:Z:9876543210"
    assert flipped.endswith("\n")
    assert flipper.flip(flipped.encode()).decode() == _record(16) + "\n"


@pytest.mark.parametrize("line", [_record(0), _record(256), _RG, "@HD\tVN:1.6"])
def test_forward_reads_and_headers_pass_through(line):
    assert ultima.FlowTagFlipper().flip(line.encode()) == line.encode()


def test_flow_tag_filter_runs_as_a_pipeline_stage():
    sam = "\n".join([_RG, _record(16), _record(0)]) + "\n"
    out = subprocess.run(
        ultima.flow_tag_filter(), input=sam.encode(), capture_output=True, check=True
    ).stdout.decode()
    lines = out.splitlines()
    assert _tag(lines[1], "t0") == "t0:Z:9876543210"
    assert lines[2] == _record(0)


def test_read_oriented_flow_tags_are_left_alone():
    read_rg = _RG.replace("tp:reference", "tp:read")
    other = "@RG\tID:B\tPL:ULTIMA\ttp:reference"
    sam = "\n".join([read_rg, other, _record(16),
                     _record(16).replace("RG:Z:Z0138", "RG:Z:B")]) + "\n"  # fmt: skip
    out = subprocess.run(
        ultima.flow_tag_filter(), input=sam.encode(), capture_output=True, check=True
    ).stdout.decode()
    lines = out.splitlines()
    assert lines[2] == _record(16)
    assert _tag(lines[3], "t0") == "t0:Z:9876543210"


def test_read_group_platform_and_flow_order():
    header = f"@HD\tVN:1.6\n{_RG}\n"
    assert ultima.is_ultima_header(header)
    assert ultima.has_flow_order(header)
    illumina = "@RG\tID:a\tPL:ILLUMINA\tFO:TGCA\n"
    assert not ultima.is_ultima_header(illumina)
    assert not ultima.has_flow_order("@RG\tID:a\tPL:ULTIMA\n")


def test_ultima_read_names_are_recognized():
    assert read_group_from_name("038266_1-Z0138-0510185343")[1] == "ULTIMA"


def test_fastq_flow_tags_are_found_in_the_comment(tmp_path):
    tagged = tmp_path / "t.fastq"
    tagged.write_text(
        f"@r1\ttp:B:c,0,1\tt0:Z:DD\n{_SEQ}\n+\nABCDEFGHIJ\n", encoding="utf-8"
    )
    plain = tmp_path / "p.fastq"
    plain.write_text(f"@SRR30784715.1 1/1\n{_SEQ}\n+\nABCDEFGHIJ\n", encoding="utf-8")
    assert ultima.fastq_has_flow_tags(tagged)
    spaced = tmp_path / "s.fastq"
    spaced.write_text(
        f"@r1 tp:B:c,0,1\tt0:Z:DD\n{_SEQ}\n+\nABCDEFGHIJ\n", encoding="utf-8"
    )
    assert ultima.fastq_has_flow_tags(spaced)
    assert not ultima.fastq_has_flow_tags(plain)


def test_realigned_read_groups_keep_flow_order_and_set_orientation():
    header = "@RG\tID:Z0138\tFO:TGCA\tPL:ULTIMA\tSM:HG008\tmc:20\ttp:read\n"
    (line,) = align.ultima_read_groups(header, None, "x")
    fields = dict(f.split(":", 1) for f in line.split("\t")[1:])
    assert fields == {"ID": "Z0138", "FO": "TGCA", "PL": "ULTIMA", "SM": "HG008",
                      "mc": "20", "tp": "reference"}  # fmt: skip
    (named,) = align.ultima_read_groups(header, "me", "x")
    assert "\tSM:me\t" in named


def _align_args(**overrides):
    values = {"platform": "ultima", "aligner": "auto", "long_read": False,
              "preset": None, "gpu": False, "r2": None}  # fmt: skip
    return AlignJob(**{**values, **overrides})


@pytest.mark.usefixtures("x64_policy")
def test_ultima_aligns_with_bwa():
    assert align.select_aligner(_align_args()) == "bwa"
    assert align.select_aligner(_align_args(aligner="bwa-mem2")) == "bwa-mem2"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"aligner": "minimap2"}, "BWA-MEM"),
        ({"gpu": True}, "flow tags"),
        ({"r2": "r2.fq"}, "single-end"),
    ],
)
@pytest.mark.usefixtures("x64_policy")
def test_ultima_refuses_what_would_lose_its_flow_data(overrides, message):
    with pytest.raises(WGSExtractError, match=message):
        align.select_aligner(_align_args(**overrides))


@needs_tools("samtools")
def test_ultima_bam_input_is_detected(tmp_path):
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:1000", _RG, _record(0)], tmp_path / "ug.bam")
    assert align.resolve_platform(None, bam) == "ultima"
    assert align.resolve_platform("illumina", bam) == "illumina"
    assert ultima.bcftools_options(bam) == (["-X", "ultima"], [])
    data = ultima.flow_data(bam, f"{_RG}\n")
    assert data.flow_aware


@needs_tools("samtools")
def test_ultima_reads_without_flow_tags_are_not_flow_aware(tmp_path):
    record = _record(0).split("\ttp:")[0] + "\tRG:Z:Z0138"
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:1000", _RG, record], tmp_path / "ug.bam")
    assert not ultima.flow_data(bam, f"{_RG}\n").flow_aware


def test_deepvariant_picks_the_ultima_model_and_image(monkeypatch):
    monkeypatch.setattr(
        ultima, "alignment_flow_data", lambda *_a: ultima.FlowData(True, True, True)
    )
    params = VcfDeepvariantParams(input=Path("ug.bam"))
    assert deepvariant._model_type(params, "ref.fa") == "ULTIMA"
    wes = dataclasses.replace(params, wes=True)
    assert deepvariant._model_type(wes, "ref.fa") == "WES"
    assert deepvariant.deepvariant_image("ULTIMA") == "google/deepvariant:gh1100-ultima"


def _samtools_reads(path) -> list[str]:
    from wgsextract_cli.core.dependencies import get_tool_path

    return subprocess.run(
        [get_tool_path("samtools"), "view", str(path)],
        capture_output=True, text=True, encoding="utf-8", check=True,
    ).stdout.splitlines()  # fmt: skip


@needs_tools("samtools")
def test_to_ubam_keeps_flow_tags_in_read_orientation(tmp_path):
    from tests.cli_helpers import run_wgsextract

    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:1000", _RG, _record(16)], tmp_path / "ug.bam")
    run_wgsextract(
        "reads",
        "convert",
        "--to",
        "ubam",
        "--input",
        bam,
        "--outdir",
        str(tmp_path / "o"),
    )
    (read,) = _samtools_reads(tmp_path / "o" / "ug_unaligned.bam")
    assert read.split("\t")[1] == "4"
    assert _tag(read, "tp") == "tp:B:c,2,1,0,0,0,0,0,-1,0,1"
    assert _tag(read, "t0") == "t0:Z:9876543210" and "\ttm:Z:A" in read


_GENOME = (
    "GATTACAGGCTTAACCGTAGCTAGGCATCGATCGTTAGCCTAGGATCCAGTCGATCGGACTTAGCAATGCGTAC"
    "CGTAGGCTAAGTCGATTGCACGTTAGCCATGGCTAGCTTAGGACTGACGTCAGTGCATCGATGCTAGCATCGAG"
)


@needs_tools("samtools", "bwa")
@pytest.mark.skipif(
    native_support.tool_unsupported_reason("gatk") is not None,
    reason="Ultima alignment is outside Linux ARM64 phase-1 qualification",
)
def test_align_ultima_bam_carries_flow_tags_through_bwa(tmp_path):
    """Realigning an Ultima BAM: a read the aligner turns around gets its tp/t0
    reversed, its read group (flow order) is kept, and it lands where it came from."""
    from tests.cli_helpers import run_wgsextract
    from tests.htslib_helpers import write_fasta

    ref = tmp_path / "ref.fa"
    write_fasta(ref, {"chr1": _GENOME * 4})
    comp = str.maketrans("ACGT", "TGCA")
    seq = _GENOME[20:120]
    tp = ",".join(str(i % 3 - 1) for i in range(len(seq)))
    t0 = "".join(chr(33 + i % 40) for i in range(len(seq)))
    # Stored as sequenced (unaligned, forward): the read is the reverse strand.
    read = (f"r1\t4\t*\t0\t0\t*\t*\t0\t0\t{seq.translate(comp)[::-1]}\t{'I' * 100}"
            f"\ttp:B:c,{tp}\tt0:Z:{t0}\tRG:Z:Z0138")  # fmt: skip
    bam = sam_to_bam([_RG, read], tmp_path / "ug.bam")
    run_wgsextract("reads", "align", "--r1", bam, "--ref", str(ref), "--outdir",
                   str(tmp_path / "o"))  # fmt: skip
    (out,) = [r for r in _samtools_reads(tmp_path / "o" / "ug_aligned.bam")
              if not int(r.split("\t")[1]) & 0x900]  # fmt: skip
    fields = out.split("\t")
    assert int(fields[1]) & 0x10 and fields[9] == seq
    assert _tag(out, "tp") == f"tp:B:c,{','.join(reversed(tp.split(',')))}"
    assert _tag(out, "t0") == f"t0:Z:{t0[::-1]}"
    from wgsextract_cli.core.alignment.metadata import get_bam_header

    header = get_bam_header(tmp_path / "o" / "ug_aligned.bam")
    assert "FO:TGCATGCA" in header and "tp:reference" in header


@pytest.mark.skipif(sys.platform == "win32", reason="the fake GATK is a script")
@needs_tools("samtools")
def test_3301_flow_input_drift_refusal_preserves_alignment_index_and_metrics(
    tmp_path, mark_flow_cram, fake_gatk
):
    from wgsextract_cli.commands.alignment.destination import AlignmentDestination

    fake_gatk()
    source = tmp_path / "aligned.sam"
    out = tmp_path / "out" / "s_aligned.cram"
    destination = AlignmentDestination(out, {"reads": source})
    destination.check()
    assert mark_flow_cram(atomic=True) == out
    destination.finalize()
    assert destination.ownership_verified
    paths = [out, Path(str(out) + ".crai"), out.parent / "s_duplicate_metrics.txt"]
    before = {path: path.read_bytes() for path in [*paths, destination.provenance]}
    destination.check()
    checked = []

    def refuse_changed_input():
        checked.append(True)
        source.write_bytes(b"changed during mapping")
        destination.before_replace()

    with pytest.raises(
        WGSExtractError, match="input reads is different, changed or unverifiable"
    ):
        mark_flow_cram(atomic=True, before_replace=refuse_changed_input)
    assert checked == [True]
    assert {path: path.read_bytes() for path in before} == before
    assert not list(out.parent.glob(".wgse_alignment_*"))


@pytest.mark.skipif(sys.platform == "win32", reason="the fake GATK is a script")
@needs_tools("samtools")
def test_flow_provenance_failure_restores_alignment_index_metrics_and_ownership(
    tmp_path, monkeypatch, mark_flow_cram, fake_gatk
):
    from wgsextract_cli.commands.alignment import destination

    fake_gatk()
    out = tmp_path / "out" / "s_aligned.cram"
    owner = destination.AlignmentDestination(out, {"reads": tmp_path / "aligned.sam"})
    owner.check()
    mark_flow_cram(atomic=True, finalize=owner.finalize)
    assert owner.ownership_verified
    paths = [
        out,
        Path(str(out) + ".crai"),
        out.parent / "s_duplicate_metrics.txt",
        owner.provenance,
    ]
    before = {path: path.read_bytes() for path in paths}
    old_inode = out.stat().st_ino
    owner.check()
    calls = []

    def fail_provenance_write(target, data):
        assert target == owner.provenance
        assert out.stat().st_ino != old_inode
        calls.append(target)
        raise OSError("cannot save ownership")

    monkeypatch.setattr(destination, "atomic_write", fail_provenance_write)
    with pytest.raises(OSError, match="cannot save ownership"):
        mark_flow_cram(atomic=True, finalize=owner.finalize)
    assert calls == [owner.provenance]
    assert {path: path.read_bytes() for path in paths} == before
    assert not list(out.parent.glob(".wgse_alignment_*"))
