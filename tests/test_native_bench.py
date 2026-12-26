"""native/bench/bench.sh measures an aligner with the computer's own tools."""

import csv
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1] / "native" / "bench" / "bench.sh"


@pytest.mark.skipif(sys.platform == "win32", reason="runs on macOS and Linux")
@pytest.mark.skipif(shutil.which("cc") is None, reason="the bench compiles a helper")
def test_a_run_writes_its_row_and_summary(tmp_path: Path) -> None:
    # #3012: macOS awk refused the program that writes the row.
    data, tools, out = (tmp_path / name for name in ("data", "tools", "out"))
    for name in (
        *(f"chr20/chr20.fa.{suffix}" for suffix in ("amb", "ann", "bwt", "pac", "sa")),
        *(f"reads/chr20-hg002_R{mate}.fastq.gz" for mate in (1, 2)),
    ):
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).touch()
    helpers = out / "helpers"
    for tool in (tools / "bwa", helpers / "metal_info"):
        tool.parent.mkdir(parents=True, exist_ok=True)
        tool.write_text("#!/bin/sh\nprintf 'read1\\t4\\n'\n", encoding="utf-8")
        tool.chmod(0o755)

    # An extra argument, so the alignments aren't compared with expected.tsv.
    completed = subprocess.run(
        ["bash", BENCH, "run", "--data", data, "--tier", "small", "--out", out,
         "--bin", f"upstream={tools}", "--configs", "bwa:cpu:+-Y", "--threads", "1"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip

    assert completed.returncode == 0, completed.stderr
    with (out / "results.tsv").open(encoding="utf-8", newline="") as table:
        (row,) = csv.DictReader(table, delimiter="\t")
    assert (row["label"], row["config"], row["status"]) == (
        "upstream",
        "bwa:cpu:+-Y",
        "pass",
    )
    assert "`bwa:cpu:+-Y`" in (out / "summary.md").read_text(encoding="utf-8")
