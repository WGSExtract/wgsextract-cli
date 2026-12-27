"""Make a deterministic dense-SNP input for >1 MiB shard IO fault tests.

Argument: new output directory. Requires samtools; no inference or model run.
"""

from __future__ import annotations

import random
import subprocess
import sys
from pathlib import Path


def main() -> None:
    root = Path(sys.argv[1]).resolve()
    root.mkdir(parents=True, exist_ok=False)
    rng = random.Random(647)
    length, read_length = 30000, 150
    with (
        (root / "reference.fa").open("w") as fasta,
        (root / "reads.sam").open("w") as sam,
    ):
        sam.write("@HD\tVN:1.6\tSO:unsorted\n")
        for chrom in range(1, 4):
            sam.write(f"@SQ\tSN:chr{chrom}\tLN:{length}\n")
        sam.write("@RG\tID:rg\tSM:dense-test\n")
        for chrom in range(1, 4):
            reference = "".join(rng.choice("ACGT") for _ in range(length))
            fasta.write(f">chr{chrom}\n")
            for i in range(0, length, 60):
                fasta.write(reference[i : i + 60] + "\n")
            if chrom == 3:
                continue
            for pair in range(3000):
                start = rng.randrange(0, length - 402)
                haplotype = rng.randrange(2)
                for mate in range(2):
                    pos = start + mate * 250
                    bases = list(reference[pos : pos + read_length])
                    for offset in range(read_length):
                        site = pos + offset
                        if (
                            1000 <= site < length - 1000
                            and site % 3 == 0
                            and (haplotype or site % 2 == 0)
                        ):
                            bases[offset] = "G" if bases[offset] == "A" else "A"
                    other = start + (1 - mate) * 250
                    sam.write(
                        f"c{chrom}p{pair}\t{99 if mate == 0 else 147}\tchr{chrom}\t{pos + 1}\t60\t150M\t=\t{other + 1}\t{400 if mate == 0 else -400}\t{''.join(bases)}\t{'F' * read_length}\tRG:Z:rg\n"
                    )
    for args in (
        ["faidx", str(root / "reference.fa")],
        ["sort", "-o", str(root / "reads.bam"), str(root / "reads.sam")],
        ["index", str(root / "reads.bam")],
    ):
        subprocess.run(["samtools", *args], check=True, timeout=60)


if __name__ == "__main__":
    main()
