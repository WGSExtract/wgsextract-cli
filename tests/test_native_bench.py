"""native/bench/bench.sh measures an aligner with the computer's own tools."""

import csv
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX benchmark shell")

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


def _bench_shell(tmp_path, body):
    definitions = BENCH.read_text().rsplit("[ $# -gt 0 ] || usage", 1)[0]
    return subprocess.run(
        ["bash", "-c", definitions + "\n" + body, str(BENCH)],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_3161_fetch_rehashes_same_size_cache(tmp_path):
    import hashlib

    data = tmp_path / "data"
    data.mkdir()
    (data / "reads").write_bytes(b"bad")
    digest = hashlib.sha256(b"yes").hexdigest()
    (data / "reads.sha256").write_text(digest)
    (tmp_path / "data.tsv").write_text(f"# tag test\nreads\t3\t{digest}\treads.bin\n")
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\necho CACHE_CORRUPTION_REFETCH >&2\nexit 1\n")
    curl.chmod(0o755)
    result = _bench_shell(
        tmp_path,
        """
        PATH=$PWD:$PATH
        here=$PWD
        tier_paths() { echo reads; }
        fetch --data "$PWD/data" --tier small --configs bwa:cpu
    """,
    )
    assert result.returncode != 0
    assert "CACHE_CORRUPTION_REFETCH" in result.stderr


def test_3161_hash_failure_is_not_a_pass(tmp_path):
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    runstat = helpers / "runstat"
    runstat.write_text('#!/bin/sh\nprintf "exit=0\\n" > "$3"\nprintf "read1\\t4\\n"\n')
    runstat.chmod(0o755)
    result = _bench_shell(
        tmp_path,
        """
        helpers=$PWD/helpers; data=$PWD; reads=unused; ref_fa=unused
        threads=1; timeout=1; power_cmd=""; balloon_pid=""; tier=small; name=test
        warm() { :; }; sampler() { sleep 10; }; vm_counters() { :; }; load1() { echo 0; }
        sha256_stdin() { cat >/dev/null; return 7; }
        run_one "$PWD/run" fake "$PWD" bwa:cpu:+-Y 1
    """,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().split("\t")[27] == "failed"


def test_3161_minimap_default_k_matches_explicit_zero(tmp_path):
    text = BENCH.read_text()
    comparison = text.split("    # Runs of a tool on a tier", 1)[1].split(
        '    summary "$out/results.tsv"', 1
    )[0]
    comparison = comparison[comparison.index("    awk ") :]
    rows = [["header"] * 28]
    for config, digest in (("mm2:cpu", "a" * 16), ("mm2:cpu:K0", "b" * 16)):
        row = ["-"] * 28
        row[3], row[5], row[25], row[27] = config, "0", digest, "pass"
        rows.append(row)
    (tmp_path / "results.tsv").write_text(
        "".join("\t".join(row) + "\n" for row in rows)
    )
    result = _bench_shell(tmp_path, "out=$PWD; threads=1\n" + comparison)
    assert result.returncode == 0, result.stderr
    with (tmp_path / "results.tsv").open() as table:
        statuses = [row[27] for row in list(csv.reader(table, delimiter="\t"))[1:]]
    assert statuses == ["inconsistent", "inconsistent"]
