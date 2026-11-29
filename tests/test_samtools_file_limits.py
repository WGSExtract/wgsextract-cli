"""Regression coverage for #1724 (samtools sort/merge descriptor limits)."""

import re
import subprocess
import sys
from unittest.mock import patch

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam
from wgsextract_cli.core.alignment.samtools_commands import (
    check_samtools_merge_fds,
    estimated_sort_spills,
)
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
def test_issue1724_raise_only_the_soft_nofile_limit(soft, hard, denied, expected):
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


def test_issue1724_estimates_peak_spills_not_total_temp_files():
    mib = 1024**2
    # 40 full buffers, each of 4 MiB, plus an uncertain partial batch.
    decoded = 160 * mib + 1
    assert estimated_sort_spills(decoded, 4, mib, consolidates=False) == 164
    assert estimated_sort_spills(decoded, 4, mib, consolidates=True) == 41
    assert estimated_sort_spills(10 * decoded, 4, mib, consolidates=True) == 64


def test_issue1724_merge_counts_all_inputs_against_effective_limit():
    resource = pytest.importorskip("resource")
    with patch.object(resource, "getrlimit", return_value=(32, 32)):
        check_samtools_merge_fds(16)
        with pytest.raises(WGSExtractError, match=r"17 input files.*32.*ulimit"):
            check_samtools_merge_fds(17)


@needs_htslib
def test_issue1724_real_sort_preflight_under_low_nofile_limit(tmp_path):
    pytest.importorskip("resource")
    seq, qual = "ACGT" * 25, "I" * 100
    records = 60_000
    lines = ["@SQ\tSN:chr1\tLN:100000"]
    lines += [
        f"read\t0\tchr1\t{i}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
        for i in range(records, 0, -1)
    ]
    source = sam_to_bam(lines, tmp_path / "reverse.bam")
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
        input_bytes=Path(source).stat().st_size,
    )
except WGSExtractError as exc:
    sys.exit(str(exc))
subprocess.run([*command, source], check=True)
"""
    args = [sys.executable, "-c", script, str(source), str(output)]
    refused = subprocess.run([*args, "1M"], capture_output=True, text=True, timeout=30)
    assert refused.returncode != 0
    assert "spill files" in refused.stderr and "ulimit -Sn" in refused.stderr
    assert not output.exists()

    sorted_run = subprocess.run(
        [*args, "4M"], capture_output=True, text=True, timeout=30, check=True
    )
    assert re.search(r"merging from [1-9]\d* files", sorted_run.stderr)
    stats = subprocess.check_output(
        ["samtools", "idxstats", str(output)], text=True, timeout=30
    )
    assert f"chr1\t100000\t{records}\t0" in stats.splitlines()
    assert output.with_suffix(".bam.bai").is_file()
