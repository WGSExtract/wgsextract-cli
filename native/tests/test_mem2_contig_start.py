"""Check the compressed suffix-array walk at the start of the reference."""

import random
import subprocess
import sys
from pathlib import Path


def _inputs(tmp_path: Path) -> tuple[Path, Path, list[int]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    rng = random.Random(236)
    sequence = "".join(rng.choice("ACGT") for _ in range(4000))
    reference = tmp_path / "reference.fa"
    reference.write_text(f">chr1\n{sequence}\n", encoding="ascii", newline="\n")
    reads = tmp_path / "reads.fq"
    # This index reaches the sentinel before a sampled row for offsets 5 and 6.
    offsets = [0, 5, 6, 500]
    with reads.open("w", encoding="ascii", newline="\n") as stream:
        for start in offsets:
            read = sequence[start : start + 100]
            stream.write(f"@read{start}\n{read}\n+\n{'I' * 100}\n")
    return reference, reads, offsets


def _check(records: list[str], offsets: list[int]) -> None:
    for start, record in zip(offsets, records, strict=True):
        fields = record.split("\t")
        expected = [f"read{start}", "0", "chr1", str(start + 1), "60", "100M"]
        assert fields[:6] == expected, record
        assert {"NM:i:0", "AS:i:100", "MD:Z:100"} <= set(fields[11:]), record


def test_mem2_contig_start(
    tmp_path: Path, aligner: str = "wgse-bwa-mem2", options: tuple[str, ...] = ()
) -> None:
    reference, reads, offsets = _inputs(tmp_path)
    subprocess.run([aligner, "index", reference], check=True)
    result = subprocess.run(
        [aligner, "mem", *options, reference, reads],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    records = [line for line in result.stdout.splitlines() if not line.startswith("@")]
    _check(records, offsets)


def test_mem3_standing_in_for_mem2(tmp_path: Path) -> None:
    """Run with both native builds and the Pixi dev environment on PATH."""
    reference, reads, offsets = _inputs(tmp_path)
    subprocess.run(["wgse-bwa-mem2", "index", reference], check=True)
    output = tmp_path / "aligned"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "wgsextract_cli",
            "reads",
            "align",
            "--ref",
            reference,
            "--r1",
            reads,
            "--outdir",
            output,
            "--aligner",
            "bwa-mem2",
            "--native-aligners",
            "auto",
            "--threads",
            "2",
        ],
        check=True,
    )
    (bam,) = output.glob("*_aligned.bam")
    sam = subprocess.check_output(["samtools", "view", "-h", bam], text=True)
    assert any(
        line.startswith("@PG")
        and "wgse-bwa-mem3" in line
        and "--compat=bwa-mem2" in line
        for line in sam.splitlines()
    )
    _check([line for line in sam.splitlines() if not line.startswith("@")], offsets)


if __name__ == "__main__":
    test_mem2_contig_start(Path(sys.argv[2]), sys.argv[1], tuple(sys.argv[3:]))
