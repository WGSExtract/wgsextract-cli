"""Check the compressed suffix-array walk at every contig start."""

import argparse
import random
import subprocess
import sys
from pathlib import Path


def _inputs(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    rng = random.Random(236)
    reference = tmp_path / "reference.fa"
    reads = tmp_path / "reads.fq"
    expected = []
    quality = "I" * 100
    complement = str.maketrans("ACGT", "TGCA")
    # Keep the original 4,000 bases in order: the suffix-array walk for
    # chr1 offsets 5 and 6 reaches the sentinel before a sampled row.
    with (
        reference.open("w", encoding="ascii", newline="\n") as fasta,
        reads.open("w", encoding="ascii", newline="\n") as fastq,
    ):
        for contig in ("chr1", "chr2", "chr3", "chr4"):
            sequence = "".join(rng.choice("ACGT") for _ in range(1000))
            fasta.write(f">{contig}\n{sequence}\n")
            for start in (*range(150), 500):
                forward = sequence[start : start + 100]
                reverse = forward.translate(complement)[::-1]
                for flag, read in ((0, forward), (16, reverse)):
                    name = f"{contig}_{start + 1}_{flag}"
                    fastq.write(f"@{name}\n{read}\n+\n{quality}\n")
                    expected.append(
                        f"{name}\t{flag}\t{contig}\t{start + 1}\t60\t100M\t*\t0\t0"
                        f"\t{forward}\t{quality}\tNM:i:0\tMD:Z:100\tAS:i:100\tXS:i:0"
                    )
    return reference, reads, expected


def _check(records: list[str], expected: list[str]) -> None:
    for record, wanted in zip(records, expected, strict=True):
        assert record == wanted, f"Expected {wanted}\nGot {record}"


def test_mem2_contig_start(
    tmp_path: Path,
    aligner: str = "wgse-bwa-mem2",
    options: tuple[str, ...] = (),
    indexer: str | None = None,
) -> None:
    reference, reads, expected = _inputs(tmp_path)
    subprocess.run([indexer or aligner, "index", reference], check=True)
    result = subprocess.run(
        [aligner, "mem", *options, reference, reads],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    records = [line for line in result.stdout.splitlines() if not line.startswith("@")]
    _check(records, expected)


def test_mem3_standing_in_for_mem2(tmp_path: Path) -> None:
    """Run with both native builds and the Pixi dev environment on PATH."""
    reference, reads, expected = _inputs(tmp_path)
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
    # The CLI adds a read group that a direct `mem` invocation does not.
    sam = subprocess.check_output(
        ["samtools", "view", "-h", "-x", "RG", bam], text=True
    )
    assert any(
        line.startswith("@PG")
        and "wgse-bwa-mem3" in line
        and "--compat=bwa-mem2" in line
        for line in sam.splitlines()
    )
    _check([line for line in sam.splitlines() if not line.startswith("@")], expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("aligner")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--indexer", help="Stock index builder for the compact mapper")
    args, options = parser.parse_known_args()
    test_mem2_contig_start(args.directory, args.aligner, tuple(options), args.indexer)
