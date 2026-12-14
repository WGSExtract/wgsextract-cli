"""Regression coverage for #1724 (samtools sort/merge descriptor limits)."""

import random
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from wgsextract_cli.commands.alignment.output import run_streamed_alignment
from wgsextract_cli.core.alignment.samtools_commands import (
    check_samtools_merge_fds,
    estimated_sort_spills,
)
from wgsextract_cli.core.atomic_output import atomic_output_mode
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.file_limits import raise_nofile_limit


@pytest.mark.parametrize(
    ("soft", "hard", "denied", "expected"),
    [
        (256, 1024, False, 1024),
        (256, None, False, 4096),
        (8192, None, False, 8192),
        (256, 1024, True, 256),
    ],
)
def test_issue1724_raise_only_the_soft_nofile_limit(
    soft: int, hard: int | None, denied: bool, expected: int
) -> None:
    resource = pytest.importorskip("resource")
    if hard is None:
        hard = resource.RLIM_INFINITY
    with (
        patch.object(resource, "getrlimit", return_value=(soft, hard)),
        patch.object(
            resource, "setrlimit", side_effect=ValueError if denied else None
        ) as set_limit,
    ):
        assert raise_nofile_limit() == expected
    if expected > soft:
        set_limit.assert_called_once_with(resource.RLIMIT_NOFILE, (expected, hard))
    elif not denied:
        set_limit.assert_not_called()


def test_issue1724_estimates_peak_spills_not_total_temp_files() -> None:
    mib = 1024**2
    # 40 full buffers, each of 4 MiB, plus an uncertain partial batch.
    decoded = 160 * mib + 1
    assert estimated_sort_spills(decoded, 4, mib, consolidates=False) == 164
    assert estimated_sort_spills(decoded, 4, mib, consolidates=True) == 41
    assert estimated_sort_spills(10 * decoded, 4, mib, consolidates=True) == 64


def test_issue1724_merge_counts_all_inputs_against_effective_limit() -> None:
    resource = pytest.importorskip("resource")
    with patch.object(resource, "getrlimit", return_value=(32, 32)):
        check_samtools_merge_fds(16)
        with pytest.raises(WGSExtractError, match=r"17 input files.*32.*ulimit"):
            check_samtools_merge_fds(17)


@needs_htslib
@pytest.mark.parametrize(
    "staged", [False, pytest.param(True, marks=needs_tools("samblaster"))]
)
def test_issue1724_rejected_alignment_preserves_output_and_does_not_start_journal(
    tmp_path: Path, staged: bool
) -> None:
    resource = pytest.importorskip("resource")
    output = tmp_path / "aligned.bam"
    index = output.with_suffix(".bam.bai")
    output.write_bytes(b"previous alignment")
    index.write_bytes(b"previous index")
    journal = tmp_path / "alignment.running"
    with (
        patch.object(resource, "getrlimit", return_value=(32, 32)),
        atomic_output_mode(False),
    ):
        for _ in range(2):
            with pytest.raises(WGSExtractError, match=r"spill.*ulimit"):
                run_streamed_alignment(
                    ["samtools", "view", "-h", str(output)],
                    str(output),
                    threads="1",
                    memory="1M",
                    fmt="BAM",
                    ref="",
                    duplicates=None,
                    expected_reads=1,
                    input_bytes=1024**3,
                    staged_mode=staged,
                    index_suffixes=(".bwt",),
                    before_write=journal.touch,
                )
    assert not journal.exists()
    assert output.read_bytes() == b"previous alignment"
    assert index.read_bytes() == b"previous index"


@needs_htslib
def test_issue1724_tiny_cram_region_can_sort_under_low_limit(tmp_path: Path) -> None:
    resource = pytest.importorskip("resource")
    reference = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 10000})
    rng = random.Random(1724)
    lines = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:10000"]
    lines += [
        f"read{i}\t0\tchr1\t{i}\t60\t100M\t*\t0\t0\t{'A' * 100}\t"
        + "".join(rng.choices("!#%+5?ABDEFGI", k=100))
        for i in range(1, 6000)
    ]
    bam = sam_to_bam(lines, tmp_path / "input.bam")
    cram = tmp_path / "input.cram"
    subprocess.run(
        ["samtools", "view", "-O", "CRAM,level=0", "-T", str(reference),
         "-o", str(cram), bam], check=True, timeout=30
    )  # fmt: skip
    subprocess.run(["samtools", "index", str(cram)], check=True, timeout=30)
    with patch.object(resource, "getrlimit", return_value=(32, 32)):
        run_wgsextract(
            "reads", "sort", "--input", str(cram), "--ref", str(reference),
            "--outdir", str(tmp_path), "--threads", "1", "--memory", "1M",
            "--region", "chr1:1-1",
        )  # fmt: skip
    result = subprocess.check_output(
        [
            "samtools",
            "view",
            "-c",
            "-T",
            str(reference),
            str(tmp_path / "input_sorted.cram"),
        ],
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert int(result) == 1


@needs_htslib
def test_issue1724_real_sort_preflight_under_low_nofile_limit(tmp_path: Path) -> None:
    pytest.importorskip("resource")
    seq, qual = "ACGT" * 25, "I" * 100
    records = 60_000
    lines = ["@SQ\tSN:chr1\tLN:100000"]
    lines += [
        f"read\t0\tchr1\t{i}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
        for i in range(records, 0, -1)
    ]
    compressed = sam_to_bam(lines, tmp_path / "reverse.bam")
    source = tmp_path / "decoded.bam"
    subprocess.run(
        ["samtools", "view", "-u", "-o", str(source), compressed],
        check=True,
        timeout=30,
    )
    output = tmp_path / "sorted.bam"
    script = """
import resource
import subprocess
import sys
from pathlib import Path

from wgsextract_cli.core.alignment.samtools_commands import get_sam_sort_cmd
from wgsextract_cli.core.errors import WGSExtractError

source, output, memory = sys.argv[1:]
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
try:
    command = get_sam_sort_cmd(
        output, threads="1", memory=memory, write_index=True,
        decoded_bytes=4 * Path(source).stat().st_size,
    )
except WGSExtractError as exc:
    sys.exit(str(exc))
subprocess.run([*command, source], check=True)
"""
    args = [sys.executable, "-c", script, str(source), str(output)]
    refused = subprocess.run(
        [*args, "1M"], capture_output=True, text=True, encoding="utf-8", timeout=30
    )
    assert refused.returncode != 0
    assert "spill files" in refused.stderr and "ulimit -Sn" in refused.stderr
    assert not output.exists()

    sorted_run = subprocess.run(
        [*args, "4M"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    assert re.search(r"merging from [1-9]\d* files", sorted_run.stderr)
    stats = subprocess.check_output(
        ["samtools", "idxstats", str(output)], text=True, encoding="utf-8", timeout=30
    )
    assert f"chr1\t100000\t{records}\t0" in stats.splitlines()
    assert output.with_suffix(".bam.bai").is_file()


@needs_htslib
def test_issue1724_highly_compressed_alignment_does_not_undercount_spills(
    tmp_path: Path,
) -> None:
    resource = pytest.importorskip("resource")
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 10000})
    seq, qual = "A" * 10_000, "I" * 10_000
    lines = ["@SQ\tSN:chr1\tLN:10000"]
    lines.extend(
        f"read{i}\t0\tchr1\t1\t60\t10000M\t*\t0\t0\t{seq}\t{qual}" for i in range(3000)
    )
    bam = sam_to_bam(lines, tmp_path / "in.bam")
    cram = tmp_path / "in.cram"
    subprocess.run(
        ["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), bam],
        check=True,
        timeout=30,
    )
    with (
        patch.object(resource, "getrlimit", return_value=(32, 32)),
        pytest.raises(WGSExtractError, match=r"spill files.*32.*ulimit"),
    ):
        run_wgsextract(
            "reads", "sort", "--input", str(cram), "--ref", str(ref), "--outdir",
            str(tmp_path), "--threads", "1", "--memory", "2M",
        )  # fmt: skip
    assert not (tmp_path / "in_sorted.cram").exists()
