import gzip
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fake_tool_launchers import only_tools, python_tool, require_bare_name_fakes
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.fakes.spawn_hooks import (
    install_tool_spawn_hooks as install_spawn_hooks,
)
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    sam_to_bam,
    snp_sample,
    vcf_calls,
    write_fasta,
    write_read_pairs,
)
from tests.prepared_data import copy_prepared, sparse_truncate
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip, fast_run_wgsextract
from wgsextract_cli import api
from wgsextract_cli.commands._extract_helpers import alignments_to_fastq
from wgsextract_cli.commands.reads import align
from wgsextract_cli.commands.reads.align import AlignJob
from wgsextract_cli.core import runtime
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.alignment.cram_staging import cram_version, needs_cram30
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions", "_fast_alignment_hooks")


@pytest.fixture
def _fast_alignment_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    install_spawn_hooks(monkeypatch, cache_bwa_index=True, cache_minimap2_index=True)


@pytest.fixture(scope="module")
def _default_snp_sample(tmp_path_factory: pytest.TempPathFactory):
    return snp_sample(tmp_path_factory.mktemp("align-snp-sample"))


@pytest.fixture(scope="module")
def _mito_snp_sample(tmp_path_factory: pytest.TempPathFactory):
    return snp_sample(tmp_path_factory.mktemp("align-mito-sample"), contig="chrM")


def _cached_short_reads(work, *, index_bwa=False):
    from tests.test_native_aligners import _prepared_short_reads

    return _prepared_short_reads(work, index_bwa=index_bwa)


def _align_args(**overrides):
    values = {
        "aligner": "auto",
        "platform": "illumina",
        "long_read": False,
        "preset": None,
    }
    values.update(overrides)
    return AlignJob(**values)


def _short_reads(work, pairs=120, duplicates=20, comment=0):
    """100 bp FR pairs from a 20 kb chr1, with the first ``duplicates`` repeated.
    FASTQ comment padding fills larger sort budgets (#781); digits avoid
    making the platform probe scan the padding as a tag key."""
    rng = random.Random(7)
    genome = "".join(rng.choice("ACGT") for _ in range(20_000))
    (work / "ref").mkdir(parents=True)
    ref = write_fasta(work / "ref" / "ref.fa", {"chr1": genome})
    starts = rng.sample(range(0, 19_600, 50), pairs)
    r1, r2 = work / "reads_R1.fq", work / "reads_R2.fq"
    write_read_pairs(genome, r1, r2, starts + starts[:duplicates], frag=400)
    if comment:
        padding = "0" * comment
        for path in (r1, r2):
            lines = path.read_text(encoding="utf-8").splitlines()
            lines[::4] = [f"{name} {padding}" for name in lines[::4]]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return Namespace(genome=genome, ref=str(ref), r1=str(r1), r2=str(r2))


def _align(reads, out, *options, paired=True):
    mates = ["--r2", reads.r2] if paired else []
    fast_run_wgsextract(
        "reads", "align", "--r1", reads.r1, *mates, "--ref", reads.ref, "--outdir", str(out),
        *options,
    )  # fmt: skip
    (bam,) = out.glob("*_aligned.bam")
    return str(bam)


def _samtools(*args):
    return run_command(["samtools", *args], capture_output=True).stdout


def _programs(bam):
    """The @PG lines of an alignment's header."""
    return [line for line in _samtools("view", "-H", bam).splitlines() if "@PG" in line]


@needs_tools("bwa", "samtools")
def test_968_auto_and_explicit_stage_threads_preserve_records(tmp_path, monkeypatch):
    reads = _cached_short_reads(tmp_path, index_bwa=True)
    _m1_core_levels(monkeypatch)
    records = []
    for label, threads, configured, expected in (
        (
            "auto",
            None,
            "auto",
            {"alignment": 8, "sort": 4, "markdup": 4, "compression": 8, "calling": 8},
        ),
        (
            "explicit",
            2,
            "auto",
            dict.fromkeys(
                ("alignment", "sort", "markdup", "compression", "calling"), 2
            ),
        ),
        (
            "config",
            None,
            3,
            dict.fromkeys(
                ("alignment", "sort", "markdup", "compression", "calling"), 3
            ),
        ),
    ):
        monkeypatch.setitem(settings, "cpu_threads", configured)
        out = tmp_path / label
        result = api.reads.align(
            api.ReadsAlignParams(
                r1=reads.r1,
                r2=reads.r2,
                ref=reads.ref,
                outdir=out,
                threads=threads,
                memory="64M",
                aligner="bwa",
                native_aligners="off",
            )
        )
        assert result.status == "ok", result.error
        assert result.manifest is not None
        manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
        assert manifest["provenance"]["params"]["thread_plan"] == expected
        (bam,) = out.glob("*_aligned.bam")
        records.append(_samtools("view", str(bam)))
        assert Path(str(bam) + ".bai").is_file()
    assert records[0] == records[1] == records[2]


def _m1_core_levels(monkeypatch):
    original_run = subprocess.run

    def sysctl_boundary(command, *args, **kwargs):
        if command[0] == "sysctl":
            return subprocess.CompletedProcess(
                command,
                0,
                "hw.perflevel0.name: Performance\n"
                "hw.perflevel0.physicalcpu: 4\n"
                "hw.perflevel1.name: Efficiency\n"
                "hw.perflevel1.physicalcpu: 4\n",
                "",
            )
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(runtime.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(runtime.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(runtime.subprocess, "run", sysctl_boundary)


@needs_tools("bwa", "samtools", "bcftools", "tabix")
@pytest.mark.parametrize("paired", [True, False])
def test_691_lossless_profiles_are_readable_by_calling_extract_and_info(
    tmp_path, paired
):
    reads = _cached_short_reads(tmp_path, index_bwa=True)
    records = []
    calls = []
    for profile in ("default", "archive", "calling", "fast"):
        out = tmp_path / profile
        result = api.reads.align(
            api.ReadsAlignParams(
                r1=reads.r1,
                r2=reads.r2 if paired else None,
                ref=reads.ref,
                outdir=out,
                format="CRAM",
                output_profile=profile,
                native_aligners="off",
                aligner="bwa",
                threads=1,
                memory="64M",
            )
        )
        (output,) = out.glob("*_aligned.cram")
        assert result.metrics["output_profile"] == profile
        assert result.manifest is not None
        assert (
            json.loads(Path(result.manifest).read_text(encoding="utf-8"))["metrics"]["output_profile"]
            == profile
        )  # fmt: skip
        if profile != "default":
            assert cram_version(str(output)) == (3, 0 if profile == "calling" else 1)
        if profile == "calling":
            assert not needs_cram30(str(output))
        if profile == "fast":
            # contract: #1130 measured the CRAM 3.1 fast preset, not level=1.
            header = _samtools("view", "-H", "-T", reads.ref, str(output))
            assert "--output-fmt-option version=3.1 --output-fmt-option fast" in header
        records.append(
            [
                (*fields[:11], tuple(sorted(fields[11:])))
                for line in _samtools("view", "-T", reads.ref, str(output)).splitlines()
                if (fields := line.split("\t"))
            ]
        )
        api.call.small(
            api.CallSmallParams(
                input=output,
                ref=reads.ref,
                outdir=out / "calls",
                threads=1,
                ploidy="2",
            )
        )
        calls.append(vcf_calls(out / "calls" / f"{output.stem}_snp.vcf.gz"))
        api.reads.extract(
            api.ReadsExtractParams(
                input=output,
                ref=reads.ref,
                outdir=out / "extract",
                region="chr1",
            )
        )
        (extracted,) = (out / "extract").glob("*.bam")
        assert int(_samtools("view", "-c", str(extracted))) == len(records[-1])
        info = api.inspect.inspect(
            api.InspectParams(input=output, ref=reads.ref, cache=False)
        )
        assert info.status == "ok"
    assert all(decoded == records[0] for decoded in records[1:])
    assert all(called == calls[0] for called in calls[1:])


@needs_tools("bwa", "samtools")
def test_691_config_profile_selects_cram_and_explicit_default_preserves_bam(
    tmp_path, monkeypatch, caplog
):
    reads = _cached_short_reads(tmp_path, index_bwa=True)
    monkeypatch.setitem(settings, "output_profile", "calling")
    caplog.set_level("INFO")
    for profile, output_format, suffix in (
        (None, None, "cram"),
        ("default", None, "bam"),
        (None, "BAM", "bam"),
    ):
        out = tmp_path / f"{suffix}-{profile or 'configured'}"
        result = api.reads.align(
            api.ReadsAlignParams(
                r1=reads.r1,
                r2=reads.r2,
                ref=reads.ref,
                outdir=out,
                output_profile=profile,
                format=output_format,
                native_aligners="off",
                aligner="bwa",
                threads=1,
                memory="64M",
            )
        )
        output = out / f"reads_aligned.{suffix}"
        assert output.is_file()
        assert result.metrics["output_profile"] == (
            "calling" if suffix == "cram" else "default"
        )
        if suffix == "cram":
            assert cram_version(str(output)) == (3, 0)
    assert "config output_profile=calling" in caplog.text


@needs_tools("bwa", "samtools")
def test_691_desktop_style_explicit_bam_overrides_config_profile(tmp_path, monkeypatch):
    reads = _cached_short_reads(tmp_path, index_bwa=True)
    monkeypatch.setitem(settings, "output_profile", "archive")
    out = tmp_path / "out"
    fast_run_wgsextract(
        "reads", "align", "--r1", reads.r1, "--r2", reads.r2, "--ref", reads.ref,
        "--format", "BAM", "--outdir", str(out), "--aligner", "bwa",
        "--native-aligners", "off", "--threads", "1", "--memory", "64M",
    )  # fmt: skip
    output = out / "reads_aligned.bam"
    assert output.is_file()
    _samtools("quickcheck", str(output))
    assert not list(out.glob("*.cram"))


@needs_tools("bwa", "samtools")
def test_691_unsupported_encoder_fails_before_writing_an_alignment(
    tmp_path, monkeypatch
):
    require_bare_name_fakes()
    reads = _cached_short_reads(tmp_path)
    bindir = tmp_path / "bin"
    python_tool(
        bindir,
        "samtools",
        "import sys\n"
        "if '--version' in sys.argv:\n"
        "    print('samtools 1.10')\n"
        "else:\n"
        "    print('unsupported CRAM output option', file=sys.stderr)\n"
        "    sys.exit(1)\n",
    )
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    out = tmp_path / "out"
    result = api.reads.align(
        api.ReadsAlignParams(
            r1=reads.r1,
            r2=reads.r2,
            ref=reads.ref,
            outdir=out,
            output_profile="archive",
            native_aligners="off",
            aligner="bwa",
            threads=1,
            memory="64M",
        ),
        check=False,
    )
    assert result.status == "failed"
    assert result.error is not None
    assert "samtools cannot write the archive" in result.error.message
    assert not out.exists() or not list(out.glob("*_aligned.*"))


@needs_tools("samtools")
def test_691_realign_checks_encoder_before_extracting_fastqs(
    tmp_path, monkeypatch, _default_snp_sample
):
    require_bare_name_fakes()
    sample = _default_snp_sample
    samtools = get_tool_path("samtools")
    bindir = tmp_path / "bin"
    python_tool(
        bindir,
        "samtools",
        "import subprocess, sys\n"
        "if '--output-fmt-option' in sys.argv: sys.exit('unsupported CRAM option')\n"
        f"sys.exit(subprocess.call([{samtools!r}, *sys.argv[1:]]))\n",
    )
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    out = tmp_path / "out"
    result = api.reads.realign(
        api.ReadsRealignParams(
            input=sample.bam,
            ref=sample.ref,
            outdir=out,
            platform="illumina",
            output_profile="archive",
            native_aligners="off",
        ),
        check=False,
    )
    assert result.error is not None
    assert "cannot write the archive" in result.error.message
    assert not list(out.rglob("*.fastq*"))
    assert not list(out.rglob("*_aligned.*"))


def test_691_explicit_pbmm2_has_a_profile_specific_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from wgsextract_cli.api import _platform_support

    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    result = api.reads.align(
        api.ReadsAlignParams(
            r1=tmp_path / "reads.fq",
            platform="hifi",
            aligner="pbmm2",
            output_profile="calling",
        ),
        check=False,
    )
    assert result.exit_code == 2
    assert result.error is not None
    assert (
        "pbmm2" in result.error.message and "--aligner minimap2" in result.error.message
    )


@pytest.mark.parametrize("command", ["align", "realign"])
@needs_tools("samtools")
def test_691_explicit_bam_conflicts_with_cram_profile_before_running(
    tmp_path, _default_snp_sample, command
):
    params = (
        api.ReadsAlignParams(
            r1=tmp_path / "reads.fq", format="BAM", output_profile="archive"
        )
        if command == "align"
        else api.ReadsRealignParams(
            input=_default_snp_sample.bam, format="BAM", output_profile="archive"
        )
    )
    run = api.reads.align if command == "align" else api.reads.realign
    result = run(params, check=False)
    assert result.exit_code == 2
    assert result.error is not None and "--format BAM" in result.error.message
    assert "--output-profile default" in result.error.message


@needs_tools("samtools", "minimap2")
def test_691_config_cram_profile_uses_minimap2_instead_of_auto_pbmm2(
    tmp_path, monkeypatch
):
    require_bare_name_fakes()
    reads = _cached_short_reads(tmp_path)
    bindir = tmp_path / "bin"
    python_tool(bindir, "pbmm2", "raise RuntimeError('pbmm2 cannot write CRAM')\n")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    monkeypatch.setitem(settings, "output_profile", "calling")
    out = tmp_path / "out"
    result = api.reads.align(
        api.ReadsAlignParams(
            r1=reads.r1,
            ref=reads.ref,
            outdir=out,
            platform="hifi",
            native_aligners="off",
            threads=1,
            memory="64M",
        )
    )
    assert result.metrics["aligner"] == "minimap2"
    (output,) = out.glob("*_aligned.cram")
    assert cram_version(str(output)) == (3, 0)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "bwa"),
        ({"platform": "ont"}, "minimap2"),
        ({"long_read": True}, "minimap2"),
        ({"preset": "sr"}, "minimap2"),
        ({"aligner": "minimap2", "preset": "ccs"}, "minimap2"),
        ({"aligner": "pbmm2", "platform": "hifi", "preset": "map-hifi"}, "pbmm2"),
    ],
)
def test_select_aligner(overrides, expected):
    assert align.select_aligner(_align_args(**overrides)) == expected


@pytest.mark.parametrize("installed", [True, False])
def test_auto_takes_pbmm2_for_pacbio_reads_when_installed(fake_pixi, installed):
    if installed:
        python_tool(fake_pixi.host_bin, "pbmm2", "")
    chosen = align.select_aligner(_align_args(platform="hifi"))
    assert chosen == ("pbmm2" if installed else "minimap2")


@pytest.mark.parametrize(
    "overrides",
    [
        {"aligner": "bwa", "platform": "ont"},
        {"aligner": "bwa", "long_read": True},
        {"aligner": "bwa", "preset": "sr"},
        {"aligner": "bwa-mem2", "platform": "hifi"},
        {"aligner": "bwa-mem2", "gpu": True},
        {"aligner": "pbmm2", "platform": "nanopore"},
        {"aligner": "pbmm2", "preset": "map-ont"},
    ],
)
def test_select_aligner_rejects_nonsensical_combinations(overrides):
    with pytest.raises(WGSExtractError):
        align.select_aligner(_align_args(**overrides))


def test_reads_stem_keeps_inner_dots():
    assert align.reads_stem("/x/HG002.chr20_R1.fastq.gz") == "HG002.chr20_R1"
    assert align.reads_stem("movie.ccs.bam") == "movie"


@needs_tools("bwa", "samtools", "samblaster")
@pytest.mark.parametrize(
    ("paired", "samblaster", "marker", "duplicates"),
    [
        (False, True, "CL:samtools markdup", 20),  # samblaster aborts on SE
        (True, True, "ID:SAMBLASTER", 40),
        (True, False, "CL:samtools markdup", 40),
    ],
)
def test_bwa_always_marks_duplicates(
    tmp_path, request, paired, samblaster, marker, duplicates
):
    reads = _cached_short_reads(tmp_path, index_bwa=True)
    if not samblaster:
        only_tools(request, "bwa", "samtools")

    bam = _align(reads, tmp_path / "out", paired=paired)

    assert any(marker in line for line in _programs(bam))
    assert _samtools("view", "-c", "-f", "0x400", bam).strip() == str(duplicates)


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize("threads", ["1", "3"])
def test_bwa_batch_size_does_not_depend_on_threads(tmp_path, monkeypatch, threads):
    reads = _cached_short_reads(tmp_path, index_bwa=(threads != "1"))
    commands = []

    def capture(command, *_args, **_kwargs):
        commands.append(list(map(str, command)))
        raise WGSExtractError("alignment command captured")

    monkeypatch.setattr(align, "run_streamed_alignment", capture)
    with pytest.raises(WGSExtractError, match="alignment command captured"):
        _align(reads, tmp_path / "out", "--threads", threads)
    (command,) = commands
    # contract: a fixed -K batch makes the alignments independent of -t
    assert command[command.index("-K") + 1] == "100000000"
    assert command[command.index("-t") + 1] == threads


@needs_tools("samtools")
def test_indexing_sort_that_spills_to_disk_keeps_every_read(tmp_path):
    """#561 review: samtools before 1.14 named its spill files after the
    ``##idx##`` output, so the second spill clashed with the first and the
    BAM kept only the first block of reads."""
    from wgsextract_cli.core.alignment.samtools_commands import get_sam_sort_cmd

    rng = random.Random(561)
    lines = ["@HD\tVN:1.6", "@SQ\tSN:c1\tLN:10000000"]
    lines += [
        f"r{i}\t0\tc1\t{rng.randint(1, 9_999_000)}\t60\t50M\t*\t0\t0\t"
        f"{'ACGT' * 12}AC\t{'I' * 50}"
        for i in range(25_000)
    ]
    sam = tmp_path / "in.sam"
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bam = tmp_path / "out.bam"
    sort = get_sam_sort_cmd(bam, threads="2", memory="1M", write_index=True)
    with sam.open("rb") as reads:
        result = run_command(sort, stdin=reads, capture_output=True)

    spills = re.search(r"merging from (\d+) files", result.stderr)
    assert spills is not None and int(spills[1]) >= 2, result.stderr

    assert int(_samtools("view", "-c", str(bam))) == 25_000
    reindexed = tmp_path / "reindexed.bai"
    _samtools("index", "-b", str(bam), str(reindexed))
    assert Path(f"{bam}.bai").read_bytes() == reindexed.read_bytes()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "in.sam",
        "out.bam",
        "out.bam.bai",
        "reindexed.bai",
    ]


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    "samblaster", [pytest.param(True, marks=needs_tools("samblaster")), False]
)
@pytest.mark.parametrize("atomic", [True, False])
def test_aligned_bam_comes_with_the_index_samtools_index_writes(
    tmp_path, request, samblaster, atomic
):
    """#545: the sorter (or markdup) indexes as it writes, in place of a
    separate pass, and the index is the one `samtools index` would write."""
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    if not samblaster:
        only_tools(request, "bwa", "samtools")
    out = tmp_path / "out"
    with atomic_output_mode(atomic):
        bam = _align(_cached_short_reads(tmp_path, index_bwa=True), out)

    reindexed = tmp_path / "reindexed.bai"
    _samtools("index", "-b", "-o", str(reindexed), bam)
    assert Path(bam + ".bai").read_bytes() == reindexed.read_bytes()
    assert not [path.name for path in out.iterdir() if "partial" in path.name]


@needs_tools("minimap2", "samtools")
@pytest.mark.parametrize(
    ("options", "preset"),
    [
        ((), "sr"),
        (("--long-read",), "map-pb"),
        (("--platform", "ont"), "map-ont"),
        (("--platform", "hifi"), "map-hifi"),
        (("--preset", "ccs"), "map-hifi"),
        (("--preset", "subread"), "map-pb"),
    ],
)
def test_minimap2_preset_follows_platform_and_marks_only_short_reads(
    tmp_path, options, preset
):
    reads = _cached_short_reads(tmp_path)
    bam = _align(
        reads, tmp_path / "out", "--aligner", "minimap2", *options, paired=False
    )

    (minimap2,) = [line for line in _programs(bam) if "\tID:minimap2\t" in line]
    # contract: the preset sets minimap2's scoring for the platform's errors.
    # #1121: a packaged wgse-minimap2 (Windows) adds --backend auto on CUDA hosts.
    assert re.search(rf"CL:minimap2 (--backend auto )?-ax {preset} ", minimap2)
    flagged = int(_samtools("view", "-c", "-f", "0x400", bam))
    assert (flagged > 0) == (preset == "sr")


_FAKE_PBMM2 = """\
import json, shutil, sys
with open({log!r}, "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
shutil.copyfile({aligned!r}, sys.argv[4])
"""


@needs_tools("samtools")
def test_pbmm2_aligns_hifi_reads_with_the_ccs_preset_and_sample(tmp_path, monkeypatch):
    require_bare_name_fakes()
    reads = _cached_short_reads(tmp_path)
    ccs = sam_to_bam(
        ["@HD\tVN:1.6\tSO:unknown", "m1/1/ccs\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII"],
        tmp_path / "HG00733.ccs.bam",
    )
    aligned = tmp_path / "pbmm2_output.bam"
    run_command(["samtools", "import", "-0", reads.r1, "-o", str(aligned)])
    log = tmp_path / "pbmm2.log"
    bindir = tmp_path / "bin"
    python_tool(bindir, "pbmm2", _FAKE_PBMM2.format(log=str(log), aligned=str(aligned)))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    out = tmp_path / "out"

    fast_run_wgsextract(
        "reads", "align", "--r1", ccs, "--ref", reads.ref, "--outdir", str(out),
        "--platform", "hifi",
    )  # fmt: skip

    (argv,) = [line for line in log.read_text(encoding="utf-8").splitlines() if '"align"' in line]  # fmt: skip
    # contract: pbmm2's preset and the read group's sample
    assert '"--preset", "CCS"' in argv and '"--sample", "HG00733"' in argv
    assert (out / "HG00733_aligned.bam.bai").exists()


@needs_tools("samtools")
def test_streamed_alignment_fails_when_an_upstream_stage_fails(tmp_path):
    # It emits a whole SAM, so the sorter completes a BAM that must not survive.
    sam = "@SQ\\tSN:c\\tLN:100\\nr\\t4\\t*\\t0\\t0\\t*\\t*\\t0\\t0\\tA\\tI\\n"
    failing_aligner = [
        sys.executable, "-c", f"import sys; sys.stdout.write('{sam}'); sys.exit(3)"
    ]  # fmt: skip
    with pytest.raises(WGSExtractError, match="exit 3"):
        align.run_streamed_alignment(
            failing_aligner,
            str(tmp_path / "out.bam"),
            threads="1",
            memory="100M",
            fmt="BAM",
            ref="ref.fa",
            duplicates=None,
        )
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize(
    ("tool", "budget", "sort_memory"),
    [
        ("bwa-mem2", "2G", "256M"),
        ("bwa-mem2", "128M", "128M"),
        ("bwa-mem2", "0.125G", "0.125G"),
        ("bwa", "2G", "2G"),
    ],
)
def test_mem2_sort_cap_respects_smaller_explicit_budgets(tool, budget, sort_memory):
    assert align.short_read_sort_memory(tool, budget) == sort_memory


def _coordinate_sorted_pairs(work, pairs=200):
    """A coordinate-sorted BAM of ``pairs`` proper pairs p000, p001, ... in
    coordinate order."""
    read = f"100M\t=\t{{mate}}\t{{tlen}}\t{'ACGT' * 25}\t{'I' * 100}"
    lines = ["@HD\tVN:1.6\tSO:unsorted", "@SQ\tSN:chr1\tLN:100000"]
    for i in range(pairs):
        pos = 1000 + 400 * i
        lines += [
            f"p{i:03d}\t99\tchr1\t{pos}\t60\t" + read.format(mate=pos + 300, tlen=400),
            f"p{i:03d}\t147\tchr1\t{pos + 300}\t60\t"
            + read.format(mate=pos, tlen=-400),
        ]
    return sam_to_bam(lines, work / "pairs.bam")


def _names(fastq):
    return Path(fastq).read_text(encoding="utf-8").splitlines()[::4]


@pytest.fixture(scope="module")
def _extracted_coordinate_pairs(tmp_path_factory):
    root = tmp_path_factory.mktemp("extracted-pairs")
    bam = _coordinate_sorted_pairs(root)
    temp_parent = root / "work"
    temp_parent.mkdir()
    r1, r2 = root / "r1.fq", root / "r2.fq"
    with pytest.MonkeyPatch.context() as mp:
        install_fast_samtools_collate(mp)
        alignments_to_fastq(
            bam, r1, r2, threads="2", memory="100M", temp_parent=temp_parent
        )
    return bam, r1, r2, temp_parent


@needs_tools("samtools")
def test_fastq_extraction_shuffles_pairs_out_of_coordinate_order(
    _extracted_coordinate_pairs,
):
    _, r1, r2, temp_parent = _extracted_coordinate_pairs
    names = _names(r1)
    assert names == _names(r2)
    assert sorted(names) == [f"@p{i:03d}" for i in range(200)]
    # Standard (randomising) collate: fast mode's coordinate order skews
    # aligners' insert-size estimates.
    assert names != sorted(names)
    assert os.listdir(temp_parent) == []


@needs_tools("samtools")
@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions"
)
def test_fastq_extraction_keeps_its_temporaries_in_temp_parent(tmp_path):
    bam = _coordinate_sorted_pairs(tmp_path)
    temp_parent = tmp_path / "read-only"
    temp_parent.mkdir(mode=0o500)
    with pytest.raises(PermissionError):
        alignments_to_fastq(
            bam, tmp_path / "r1.fq", tmp_path / "r2.fq", threads="1",
            memory="100M", temp_parent=temp_parent,
        )  # fmt: skip


@needs_tools("samtools")
@pytest.mark.parametrize("mode", ["files", "files-se"])
def test_paired_extraction_warns_about_reads_it_leaves_out(tmp_path, caplog, mode):
    read = "\t*\t0\t0\t*\t*\t0\t0\tACGT\tIIII"
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:unsorted",
            f"p\t77{read}",
            f"p\t141{read}",
            f"se\t4{read}",
            f"both\t205{read}",
        ],  # fmt: skip
        tmp_path / "x.bam",
    )
    se = tmp_path / "se.fq"
    common = {"threads": "1", "memory": "100M", "temp_parent": tmp_path}
    alignments_to_fastq(
        bam, tmp_path / "r1.fq", tmp_path / "r2.fq",
        out_other=se if mode == "files-se" else None, **common,
    )  # fmt: skip
    if mode == "files-se":
        assert se.read_text(encoding="utf-8").count("\n") == 8 and "neither" not in caplog.text  # fmt: skip
    else:
        assert "2 primary reads flagged neither first nor second" in caplog.text


@needs_tools("samtools")
def test_streamed_extraction_orders_pairs_like_file_extraction(
    tmp_path, _extracted_coordinate_pairs
):
    from wgsextract_cli.commands._extract_helpers import paired_fastq_stream
    from wgsextract_cli.core.utils import run_pipeline

    bam, r1, _, _ = _extracted_coordinate_pairs
    common = {"threads": "2", "memory": "100M", "temp_parent": tmp_path}
    with (
        paired_fastq_stream(bam, **common) as stream,
        (tmp_path / "pairs.fq").open("wb") as pairs,
    ):
        run_pipeline(stream.stages, stdout=pairs)

    assert _names(tmp_path / "pairs.fq")[::2] == _names(r1)


def test_collate_buckets_fit_the_memory_budget(tmp_path):
    from wgsextract_cli.commands._extract_helpers import _collate_buckets

    cram = tmp_path / "x.cram"
    sparse_truncate(cram, 8 * 1024**3)  # 30x CRAM: ~560 GB of records in memory
    assert _collate_buckets(str(cram), "12", "1300M") == 64
    assert _collate_buckets(str(cram), "4", "1G") == 140
    assert _collate_buckets(str(cram), "1", "512M") == 200
    assert _collate_buckets(str(tmp_path / "missing.bam"), "1", "1G") == 64


def test_streamed_collate_uses_file_extractions_bucket_count(tmp_path):
    from wgsextract_cli.commands._extract_helpers import (
        _collate_buckets,
        paired_fastq_stream,
    )

    bam = tmp_path / "large.bam"
    sparse_truncate(bam, 5 * 1024**3)
    for threads, memory in (("8", "2G"), ("2", "512M"), ("1", "100M")):
        with paired_fastq_stream(
            bam, threads=threads, memory=memory, temp_parent=tmp_path
        ) as stream:
            collate = stream.stages[1]
        # contract: collate's pair order depends on its bucket count, and
        # streamed realignment must reproduce file extraction's alignments
        assert collate[collate.index("-n") + 1] == str(
            _collate_buckets(bam, threads, memory)
        )


def test_collate_working_memory_holds_the_largest_bucket_of_records(tmp_path):
    from wgsextract_cli.commands._extract_helpers import collate_working_memory

    bam = tmp_path / "x.bam"
    sparse_truncate(bam, 64 * 1024**3)  # 200 buckets at 6 x 1G
    mib = 1024**2
    whole_genome = collate_working_memory(
        bam, "6", "1G", records=800_000_000, max_record_bytes=600
    )
    # 4M records per bucket, each in a 1 KiB buffer plus its overhead.
    assert 4_000_000 * 1152 < whole_genome - 64 * mib < 4_020_000 * 1152
    assert collate_working_memory(
        bam, "6", "1G", records=800_000_000, max_record_bytes=1025
    ) > 1.8 * (whole_genome - 64 * mib)
    assert (
        collate_working_memory(
            bam, "6", "1G", records=400_000_000, max_record_bytes=600
        )
        < whole_genome
    )
    # Without a count or sample: the file-size expansion of one bucket.
    expected = math.ceil(64 * 1024**3 * 30 / 200) + 64 * mib
    assert collate_working_memory(bam, "6", "1G") == expected


@needs_htslib
def test_mito_vcf_calls_haploid_genotypes(tmp_path, _mito_snp_sample):
    sample = _mito_snp_sample
    out = tmp_path / "out"
    fast_run_wgsextract(
        "call", "mt", "-i", sample.bam, "--ref", sample.ref, "-o", str(out)
    )
    assert vcf_calls(out / "s_MT.vcf.gz") == [(*call[:4], "1") for call in sample.calls]
    assert sorted(os.listdir(out)) == ["s_MT.vcf.gz", "s_MT.vcf.gz.tbi"]


@needs_htslib
def test_mito_vcf_failure_removes_its_temporary_bam(tmp_path, _mito_snp_sample):
    sample = _mito_snp_sample
    bad_ref = tmp_path / "ref.fa"
    copy_prepared(Path(sample.ref), bad_ref)
    # A corrupt reference index: mpileup fails, after the chrM reads are
    # extracted.
    Path(f"{bad_ref}.fai").write_text("chrM\tnot-a-length\n", encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="bcftools mpileup"):
        fast_run_wgsextract(
            "call", "mt", "-i", sample.bam, "--ref", str(bad_ref), "-o", str(out)
        )
    assert os.listdir(out) == []


@needs_tools("samtools")
def test_realign_rejects_bad_aligner_before_extracting(tmp_path, _default_snp_sample):
    sample = _default_snp_sample
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="short-read"):
        fast_run_wgsextract(
            "reads", "realign", "-i", sample.bam, "--ref", sample.ref, "-o", str(out),
            "--aligner", "bwa", "--platform", "ont",
        )  # fmt: skip
    assert not out.exists() or os.listdir(out) == []


@needs_tools("samtools")
def test_repair_bam_streams_through_real_samtools(tmp_path):
    sam = tmp_path / "ftdna.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:unsorted\n"
        "@SQ\tSN:chr1\tLN:1000\n"
        "read 1\t0\tchr1\t100\t60\t10M\t*\t0\t0\tAAAAAAAAAA\t##########\n",
        encoding="utf-8",
    )
    source = tmp_path / "ftdna.bam"
    subprocess.run(
        [shutil.which("samtools") or get_tool_path("samtools"), "view", "-b"]
        + ["-o", str(source), str(sam)],
        check=True,
    )

    api.reads.repair(api.ReadsRepairParams(input=source))

    output = tmp_path / "WGSEv6" / "ftdna_repaired.bam"
    view = subprocess.run(
        [shutil.which("samtools") or get_tool_path("samtools"), "view", str(output)],
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    assert view.stdout.startswith("read:1\t")


def test_repair_bam_reports_unreadable_input(tmp_path):
    if get_tool_path("samtools") is None:
        pytest.skip("samtools missing")
    source = tmp_path / "broken.bam"
    source.write_bytes(b"not a bam")
    with pytest.raises(api.CommandFailed, match="broken.bam"):
        api.reads.repair(api.ReadsRepairParams(input=source))
    assert not (tmp_path / "WGSEv6" / "broken_repaired.bam").exists()


@needs_tools("samtools")
def test_markdup_fallback_marks_a_duplicate_pair(tmp_path):
    """Two identical pairs from the aligner: the second is flagged a duplicate."""
    seq, qual = "ACGT" * 25, "I" * 100
    sam = tmp_path / "aligned.sam"
    sam.write_text(
        "@SQ\tSN:chr1\tLN:10000\n"
        + "".join(
            f"p{i}\t99\tchr1\t100\t60\t100M\t=\t400\t400\t{seq}\t{qual}\n"
            f"p{i}\t147\tchr1\t400\t60\t100M\t=\t100\t-400\t{seq}\t{qual}\n"
            for i in range(2)
        ), encoding="utf-8"
    )  # fmt: skip
    out = str(tmp_path / "out.bam")
    align.run_streamed_alignment(
        # The aligner's stand-in: prints the SAM (Windows has no `cat`).
        [
            sys.executable,
            "-c",
            "import shutil, sys; shutil.copyfileobj(open(sys.argv[1], 'rb'), sys.stdout.buffer)",
            str(sam),
        ],
        out,
        threads="1",
        memory="100M",
        fmt="BAM",
        ref="unused.fa",
        duplicates="markdup",
    )
    flags = run_command(
        ["samtools", "view", out], capture_output=True
    ).stdout.splitlines()
    assert sorted(bool(int(r.split("\t")[1]) & 0x400) for r in flags) == [
        False,
        False,
        True,
        True,
    ]


@needs_tools("samtools")
def test_gene_lookup_uses_the_inputs_build_and_rejects_t2t(tmp_path):
    from wgsextract_cli.commands._extract_helpers import region_or_gene

    t2t = {"chr1": 248387328, "chrX": 154259566, "chrY": 62460029, "chrM": 16569}
    bam = sam_to_bam(
        ["@HD\tVN:1.6\tSO:coordinate"]
        + [f"@SQ\tSN:{name}\tLN:{length}" for name, length in t2t.items()],
        tmp_path / "x.bam",
    )
    ref = tmp_path / "hg38_named_but_t2t.fa"
    ref.write_text("".join(f">{name}\nA\n" for name in t2t), encoding="utf-8")
    (tmp_path / "hg38_named_but_t2t.fa.fai").write_text(
        "".join(f"{name}\t{length}\t0\t1\t2\n" for name, length in t2t.items()), encoding="utf-8"
    )  # fmt: skip
    with pytest.raises(WGSExtractError, match="hg19/hg38"):
        region_or_gene(None, "BRCA1", bam, str(ref))


def _paired_cram(work, genome):
    """Read pairs from ``genome``, aligned and encoded as a CRAM against
    ``work/encoded/ref.fa``."""
    reads = Namespace(
        ref=str(write_fasta(work / "encoded" / "ref.fa", {"chr1": genome})),
        r1=str(work / "in_R1.fq"),
        r2=str(work / "in_R2.fq"),
    )
    rng = random.Random(3)
    starts = [rng.randrange(0, len(genome) - 400) for _ in range(100)]
    write_read_pairs(genome, Path(reads.r1), Path(reads.r2), starts, frag=400)
    bam = _align(reads, work / "aligned")
    cram = str(work / "in.cram")
    run_command(["samtools", "view", "-C", "-T", reads.ref, "-o", cram, bam])
    return cram, reads.ref


@pytest.fixture(scope="module")
def _paired_cram_fixture(tmp_path_factory):
    root = tmp_path_factory.mktemp("paired-cram")
    rng = random.Random(5)
    genome = "".join(rng.choice("ACGT") for _ in range(20_000))
    unrelated = "".join(rng.choice("ACGT") for _ in range(20_000))
    with pytest.MonkeyPatch.context() as mp:
        install_tool_version_cache(mp)
        install_spawn_hooks(mp, cache_bwa_index=True)
        cram, encoded = _paired_cram(root, genome)
    # Move the encoding FASTA away from the path recorded in the CRAM header
    # so decoding can only succeed via each test's library or target copy.
    backup_ref = root / "backup" / "ref.fa"
    copy_prepared(Path(encoded), backup_ref)
    copy_prepared(Path(encoded + ".fai"), Path(f"{backup_ref}.fai"))
    Path(encoded).unlink()
    inputs = sorted(
        line
        for f in root.glob("in_R?.fq")
        for line in f.read_text(encoding="utf-8").splitlines()[1::4]
    )
    return Namespace(
        genome=genome,
        unrelated=unrelated,
        cram=cram,
        encoded=str(backup_ref),
        inputs=inputs,
    )


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize("decoder", ["library", "target"])
@pytest.mark.usefixtures("reference_memory_capacity")
def test_realign_decodes_a_cram_input_with_the_fasta_it_was_encoded_with(
    tmp_path, request, monkeypatch, _paired_cram_fixture, decoder
):
    from tests.test_native_aligners import _copy_reference_index

    if sys.platform != "win32":
        only_tools(
            request,
            "bwa",
            "samtools",
            *(["samblaster"] if shutil.which("samblaster") else []),
        )
        install_tool_version_cache(monkeypatch)
    fx = _paired_cram_fixture
    cram = str(tmp_path / "in.cram")
    copy_prepared(Path(fx.cram), Path(cram))
    library = tmp_path / "library"
    write_fasta(library / "genomes" / "other.fa", {"chr1": fx.genome[:5000]})
    if decoder == "library":
        copy_prepared(Path(fx.encoded), library / "genomes" / "match.fa")
        copy_prepared(Path(fx.encoded + ".fai"), library / "genomes" / "match.fa.fai")
        # Realign onto another build whose chr1 can't decode the CRAM: the
        # reads' sequence is chr2 there.
        target = write_fasta(
            tmp_path / "target" / "ref.fa",
            {"chr1": fx.unrelated, "chr2": fx.genome},
        )
    else:
        target = write_fasta(tmp_path / "encoded" / "ref.fa", {"chr1": fx.genome})
    if decoder == "library":
        _copy_reference_index(
            target, target.read_bytes(), "bwa", bwa_index.INDEX_SUFFIXES
        )
    monkeypatch.setitem(settings, "reference_library", str(library))
    out = tmp_path / "out"

    fast_run_wgsextract(
        "reads", "realign", "-i", cram, "--ref", str(target), "-o", str(out)
    )

    (bam,) = out.glob("*.bam")
    mapped = _samtools("view", "-F", "0x904", str(bam)).splitlines()
    assert len(mapped) == 200
    contig = "chr2" if decoder == "library" else "chr1"
    assert {r.split("\t")[2] for r in mapped} == {contig}
    recovered = _samtools("fastq", "-F", "0x900", str(bam)).splitlines()[1::4]
    assert sorted(recovered) == fx.inputs


@needs_tools("samtools")
def test_realign_cram_input_without_matching_reference_errors(
    tmp_path, monkeypatch, _default_snp_sample
):
    rng = random.Random(5)
    genome = "".join(rng.choice("ACGT") for _ in range(3000))
    sample = _default_snp_sample
    library = tmp_path / "library"
    write_fasta(library / "genomes" / "other.fa", {"chr1": genome[:1000]})
    target = write_fasta(tmp_path / "target" / "ref.fa", {"chr1": genome})
    monkeypatch.setitem(settings, "reference_library", str(library))
    with pytest.raises(WGSExtractError, match="--input-ref"):
        fast_run_wgsextract(
            "reads", "realign", "-i", sample.cram, "--ref", str(target),
            "-o", str(tmp_path / "out"),
        )  # fmt: skip


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("HG00096.hg19-mini_R1", "HG00096.hg19-mini"),
        ("sample_1", "sample"),
        ("sample_R1_001", "sample_001"),
        ("sample.2_001", "sample_001"),
        ("R1_sample", "sample"),
        ("sample_read1.trimmed", "sample.trimmed"),
        ("sample", "sample"),
    ],
)
def test_pair_stem_drops_only_the_mate_marker(stem, expected):
    from wgsextract_cli.core.genome_library import pair_stem

    assert pair_stem(stem) == expected


def test_2642_piped_samtools_stages_split_thread_budget(tmp_path):
    from wgsextract_cli.commands._extract_helpers import _fastq_stages
    from wgsextract_cli.commands.alignment.output import _sort_and_mark_stages

    def effective_samtools_threads(stage) -> int:
        tokens = [str(t) for t in stage]
        return 1 + int(tokens[tokens.index("-@") + 1]) if "-@" in tokens else 1

    bam = tmp_path / "in.bam"
    bam.write_bytes(b"")
    file_stages = _fastq_stages(
        bam,
        tmp_path / "r1.fastq.gz",
        tmp_path / "r2.fastq.gz",
        threads="16",
        memory="1G",
        temporary=str(tmp_path),
        singletons=tmp_path / "single.fq",
    )
    file_threads = [effective_samtools_threads(stage) for stage in file_stages]
    assert sum(file_threads) == 16
    assert file_threads[1] <= 2

    stream_stages = _fastq_stages(
        bam,
        "-",
        "-",
        threads="4",
        memory="1G",
        temporary=str(tmp_path),
        singletons=tmp_path / "single.fq",
    )
    stream_threads = [effective_samtools_threads(stage) for stage in stream_stages]
    assert stream_threads == [2, 1, 1]
    assert "-@" not in stream_stages[1] and "-@" not in stream_stages[2]

    # Low budgets (1 or 2 across 3 stages) must emit no -@ extra worker flags.
    for low in ("1", "2"):
        low_stages = _fastq_stages(
            bam,
            "-",
            "-",
            threads=low,
            memory="1G",
            temporary=str(tmp_path),
            singletons=tmp_path / "single.fq",
        )
        assert all("-@" not in stage for stage in low_stages)

    markdup_stages = _sort_and_mark_stages(
        str(tmp_path / "out.bam"),
        threads="12",
        memory="512M",
        fmt="BAM",
        ref=str(tmp_path / "ref.fa"),
        input_bytes=1024,
    )
    markdup_threads = [effective_samtools_threads(stage) for stage in markdup_stages]
    assert "fixmate" in markdup_stages[0]
    assert markdup_threads[0] <= 2
    assert sum(markdup_threads) == 12

    low_markdup = _sort_and_mark_stages(
        str(tmp_path / "out_low.bam"),
        threads="2",
        memory="512M",
        fmt="BAM",
        ref=str(tmp_path / "ref.fa"),
        input_bytes=1024,
    )
    assert all("-@" not in stage for stage in low_markdup)


def test_2642_streamed_realignment_allocates_unified_thread_budget(tmp_path):
    from wgsextract_cli.commands._extract_helpers import _fastq_stages
    from wgsextract_cli.commands.alignment.output import _sort_and_mark_stages
    from wgsextract_cli.commands.realignment.steps import _streaming_thread_plan
    from wgsextract_cli.core.alignment.samtools_commands import get_sam_sort_cmd

    def effective_samtools_threads(stage) -> int:
        tokens = [str(t) for t in stage]
        return 1 + int(tokens[tokens.index("-@") + 1]) if "-@" in tokens else 1

    bam = tmp_path / "in.bam"
    bam.write_bytes(b"")
    for budget in (8, 12, 16, 32):
        for duplicates in ("samblaster", "markdup", None):
            upstream_t, mapper_t, sort_t = _streaming_thread_plan(
                budget, duplicates=duplicates
            )
            assert mapper_t < budget
            upstream_stages = _fastq_stages(
                bam,
                "-",
                "-",
                threads=str(upstream_t),
                memory="1G",
                temporary=str(tmp_path),
                singletons=tmp_path / "single.fq",
            )
            upstream_eff = sum(
                effective_samtools_threads(stage) for stage in upstream_stages
            )
            if duplicates == "markdup":
                downstream_stages = _sort_and_mark_stages(
                    str(tmp_path / "out.bam"),
                    threads=str(sort_t),
                    memory="512M",
                    fmt="BAM",
                    ref=str(tmp_path / "ref.fa"),
                    input_bytes=1024,
                )
                downstream_eff = sum(
                    effective_samtools_threads(stage) for stage in downstream_stages
                )
            else:
                sort_cmd = get_sam_sort_cmd(
                    str(tmp_path / "out.bam"),
                    str(sort_t),
                    "512M",
                    fmt="BAM",
                    reference=str(tmp_path / "ref.fa"),
                    write_index=True,
                    input_bytes=1024,
                    total_threads=True,
                )
                downstream_eff = effective_samtools_threads(sort_cmd) + (
                    1 if duplicates == "samblaster" else 0
                )
            assert upstream_eff + mapper_t + downstream_eff <= budget


@needs_tools("minimap2", "samtools")
@pytest.mark.parametrize("dry_run", [False, True])
def test_align_missing_reference_names_install_destination(tmp_path, dry_run):
    from wgsextract_cli.core.pixi_tools import _join_command

    r1 = tmp_path / "reads.fq"
    r1.write_text("@r1\nACTG\n+\nIIII\n", encoding="ascii")
    library = tmp_path / "empty reference library"
    library.mkdir()

    with pytest.raises(api.CommandFailed) as exc:
        api.reads.align(
            api.ReadsAlignParams(
                r1=r1,
                ref=library,
                aligner="minimap2",
                platform="illumina",
                dry_run=dry_run,
            )
        )

    assert exc.value.result.exit_code == 3
    advice = str(exc.value)
    assert f"wgsextract ref list {_join_command(['--ref', str(library)])}" in advice
    assert (
        f"wgsextract ref get <CODE> {_join_command(['--ref', str(library)])}" in advice
    )
    assert "matching FASTA with --ref" in advice


@pytest.mark.parametrize("dry_run", [False, True])
@needs_tools("minimap2", "samtools")
def test_align_requires_a_fasta_when_library_has_more_than_one(tmp_path, dry_run):
    r1 = tmp_path / "reads.fq"
    r1.write_text("@r1\nACTG\n+\nIIII\n", encoding="ascii")
    library = tmp_path / "reference library"
    library.mkdir()
    first = write_fasta(library / "first.fa", {"chr1": "ACTG"})
    second = write_fasta(library / "second.fa", {"chr1": "TGAC"})
    outdir = tmp_path / "out"

    with pytest.raises(api.CommandFailed, match="pass --ref <FASTA>") as exc:
        api.reads.align(
            api.ReadsAlignParams(
                r1=r1,
                ref=library,
                outdir=outdir,
                aligner="minimap2",
                platform="illumina",
                dry_run=dry_run,
            )
        )

    assert str(first) in str(exc.value)
    assert str(second) in str(exc.value)
    assert not list(outdir.glob("*.bam"))
    assert not list(outdir.glob("*.steps.json"))


@needs_tools("minimap2", "samtools")
def test_align_dry_run_reuses_alignment_after_library_grows(tmp_path):
    library = tmp_path / "references"
    library.mkdir()
    rng = random.Random(2787)
    seq = "".join(rng.choices("ACGT", k=1200))
    reference = fast_bgzip(library / "hs38.fa.gz", f">chr1\n{seq}\n")
    run_command(["samtools", "faidx", reference])
    r1 = tmp_path / "sample_R1.fastq"
    r2 = tmp_path / "sample_R2.fastq"
    write_read_pairs(seq, r1, r2, range(0, 700, 100))
    outdir = tmp_path / "out"
    params = api.ReadsAlignParams(
        r1=r1,
        r2=r2,
        ref=library,
        outdir=outdir,
        aligner="minimap2",
        platform="illumina",
    )
    api.reads.align(params)
    (alignment,) = outdir.glob("*.bam")
    original_mtime = alignment.stat().st_mtime_ns
    write_fasta(library / "second.fa", {"chr1": "TGAC"})

    api.reads.align(params)
    assert alignment.stat().st_mtime_ns == original_mtime
    dry = api.reads.align(replace(params, dry_run=True))
    stages = dry.details["stage_plan"]["stages"]
    assert stages[0]["action"] == "reuse"
    assert alignment.stat().st_mtime_ns == original_mtime


@needs_tools("minimap2", "samtools")
def test_2787_reads_align_dry_run_and_step_resume(tmp_path):
    from wgsextract_cli import api

    rng = random.Random(2787)
    seq = "".join(rng.choices("ACGT", k=1200))
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": seq})
    r1 = tmp_path / "sample_R1.fastq"
    r2 = tmp_path / "sample_R2.fastq"
    write_read_pairs(seq, r1, r2, range(0, 700, 100))

    dry_dir = tmp_path / "dry_out"
    dry = api.reads.align(
        api.ReadsAlignParams(
            r1=r1,
            r2=r2,
            ref=ref,
            outdir=dry_dir,
            aligner="minimap2",
            platform="illumina",
            dry_run=True,
        )
    )
    assert dry.exit_code == 0
    assert dry.details["dry_run"] is True
    assert dry.details["aligner"] == "minimap2"
    assert not any(Path(path).exists() for path in dry.details["outputs"])
    assert not list(dry_dir.glob("*.bam*"))
    assert not list(dry_dir.glob("*.steps.json"))

    out_dir = tmp_path / "run_out"
    params = api.ReadsAlignParams(
        r1=r1,
        r2=r2,
        ref=ref,
        outdir=out_dir,
        aligner="minimap2",
        platform="illumina",
        threads=1,
    )
    first = api.reads.align(params)
    assert first.exit_code == 0
    aligned = Path(dry.details["outputs"][0].replace("dry_out", "run_out"))
    journal = Path(f"{aligned}.steps.json")
    assert aligned.is_file()
    assert journal.is_file()
    first_mtime = aligned.stat().st_mtime_ns

    # Second run skips completed align + index steps via the step journal.
    resumed = api.reads.align(params)
    assert resumed.exit_code == 0
    assert aligned.stat().st_mtime_ns == first_mtime

    # --force-step align re-runs the align step.
    old_mtime = 1_000_000_000
    os.utime(aligned, ns=(old_mtime, old_mtime))
    forced = api.reads.align(
        api.ReadsAlignParams(
            r1=r1,
            r2=r2,
            ref=ref,
            outdir=out_dir,
            aligner="minimap2",
            platform="illumina",
            threads=1,
            force_steps=("align",),
        )
    )
    assert forced.exit_code == 0
    assert aligned.stat().st_mtime_ns > old_mtime
    assert journal.is_file()


@pytest.mark.parametrize(
    ("stem", "mate", "expected"),
    [
        ("sample_S1_L001_R1_001", "sample_S1_L001_R2_001", "sample_S1_L001_001"),
        ("sample_1", "sample_2", "sample"),
        ("sample_2", "sample_1", "sample"),
        ("sample.R1", "sample.R2", "sample"),
        ("run.R1.sample_1", "run.R1.sample_2", "run.R1.sample"),
        ("run.R2.sample_1", "run.R2.sample_2", "run.R2.sample"),
        ("s_R2_001_val_2", "s_R1_001_val_1", "s_001_val_1"),
        ("s_R1_rep_1", "s_R2_rep_1", "s_rep_1"),
        ("s_R1_rep_2", "s_R2_rep_2", "s_rep_2"),
        ("s_R1.trimmed_val_1", "s_R2.trimmed_val_2", "s.trimmed_val_1"),
        ("1_001", "2_001", "_001"),
    ],
)
def test_read_pair_output_paths(tmp_path, stem, mate, expected):
    from wgsextract_cli.commands.alignment.common import aligned_output_path

    for fmt, suffix in (("BAM", ".bam"), ("CRAM", ".cram")):
        output = aligned_output_path(
            str(tmp_path), f"{stem}.fq.gz", f"{mate}.fq.gz", fmt
        )
        assert Path(output) == tmp_path / f"{expected}_aligned{suffix}"


@pytest.mark.parametrize(
    ("stem", "sample"),
    [
        ("sample_S1_L001_R1_001", "sample_S1_L001_001"),
        ("sample_1", "sample"),
        ("sample_2", "sample"),
        ("sample.R1", "sample"),
        ("run.R1.sample_1", "run.sample_1"),
        ("run.R2.sample_1", "run.sample_1"),
        ("s_R2_001_val_2", "s_001_val_2"),
        ("1_001", "_001"),
    ],
)
@pytest.mark.parametrize("kind", ["standard", "ultima"])
def test_read_group_headers_keep_legacy_sample_names(stem, sample, kind):
    from wgsextract_cli.commands.alignment.read_groups import (
        read_group,
        ultima_read_groups,
    )

    if kind == "standard":
        assert f"\\tSM:{sample}\\tLB:{sample}\\t" in read_group(stem)
        assert "\\tSM:chosen\\tLB:chosen\\t" in read_group(stem, sample="chosen")
    else:
        (group,) = ultima_read_groups("@RG\tID:original\tFO:TACG", None, stem)
        assert f"\tSM:{sample}\t" in group


@needs_tools("minimap2", "bwa", "samtools")
@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("suffix", [".fq", ".fq.bgz"])
@pytest.mark.parametrize("aligner", ["minimap2", "bwa"])
def test_alignment_preserves_legacy_read_group_ids_and_samples(
    tmp_path, paired, aligner, suffix
):
    reads = _cached_short_reads(tmp_path)
    for side in (1, 2):
        target = tmp_path / f"run.R1.sample_{side}{suffix}"
        shutil.copyfile(getattr(reads, f"r{side}"), target)
        if suffix.endswith(".bgz"):
            target.write_bytes(gzip.compress(target.read_bytes()))
        setattr(reads, f"r{side}", str(target))
    bam = _align(
        reads,
        tmp_path / "out",
        "--aligner",
        aligner,
        "--native-aligners",
        "off",
        "--threads",
        "1",
        "--format",
        "BAM",
        paired=paired,
    )
    group = next(
        line
        for line in _samtools("view", "-H", bam).splitlines()
        if line.startswith("@RG\t")
    )
    fields = dict(field.split(":", 1) for field in group.split("\t")[1:])
    tail = ".fq" if suffix.endswith(".bgz") else ""
    assert fields["ID"] == ("run.sample_1" if paired else "run.R1.sample_1") + tail
    sample = "run.sample_1.fq" if tail else ("run.sample" if paired else "run.sample_1")
    assert fields["SM"] == fields["LB"] == sample


@needs_tools("samtools")
@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("suffix", [".fq", ".fq.bgz"])
def test_gpu_preserves_legacy_read_group_fields(tmp_path, monkeypatch, paired, suffix):
    from wgsextract_cli.commands.alignment import gpu
    from wgsextract_cli.core import parabricks

    reads = _cached_short_reads(tmp_path)
    for side in (1, 2):
        target = tmp_path / f"run.R1.sample_{side}{suffix}"
        shutil.copyfile(getattr(reads, f"r{side}"), target)
        if suffix.endswith(".bgz"):
            target.write_bytes(gzip.compress(target.read_bytes()))
        setattr(reads, f"r{side}", str(target))
    job = AlignJob(
        r1=reads.r1,
        r2=reads.r2 if paired else None,
        ref=reads.ref,
        outdir=str(tmp_path / "out"),
        threads=1,
        memory="64M",
    )
    monkeypatch.setattr(parabricks, "verify_parabricks", lambda: None)
    monkeypatch.setattr(parabricks, "host_path", lambda path: path)
    monkeypatch.setattr(parabricks, "plan_gpu_memory", lambda *args, **kwargs: [])
    monkeypatch.setattr(gpu, "ensure_bwa_index", lambda *_: None)
    monkeypatch.setattr(gpu, "ensure_bwa_alt_file", lambda *_: None)
    calls = []

    def capture_gpu_command(tool, options, paths):
        calls.append((tool, options))
        raise RuntimeError("GPU execution boundary")

    monkeypatch.setattr(parabricks, "run_pbrun", capture_gpu_command)
    tail = ".fq" if suffix.endswith(".bgz") else ""
    if paired:
        with pytest.raises(RuntimeError, match="GPU execution boundary"):
            gpu._align_gpu_bwa(job)
        options = calls[0][1]
        group = next(arg for arg in options if arg.startswith("@RG"))
        sample = "run.sample_1.fq" if tail else "run.sample"
        assert group == (
            f"@RG\\tID:run.sample_1{tail}\\tSM:{sample}\\tLB:{sample}"
            f"\\tPL:ILLUMINA\\tPU:run.sample_1{tail}"
        )
    else:
        with pytest.raises(RuntimeError, match="GPU execution boundary"):
            gpu._align_gpu_minimap2(job, "map-ont")
        options = calls[0][1]
        assert options[options.index("--read-group-sm") + 1] == "run.sample_1" + tail
        assert options[options.index("--read-group-lb") + 1] == "run.sample_1" + tail
        assert (
            options[options.index("--read-group-id-prefix") + 1]
            == "run.R1.sample_1" + tail
        )
