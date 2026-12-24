"""Check the compressed suffix-array walk at the start of the reference."""

import random
import subprocess
import sys
from pathlib import Path


def test_mem2_contig_start(tmp_path: Path, aligner: str = "wgse-bwa-mem2") -> None:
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
    subprocess.run([aligner, "index", reference], check=True)
    result = subprocess.run(
        [aligner, "mem", reference, reads],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    records = [line for line in result.stdout.splitlines() if not line.startswith("@")]
    for start, record in zip(offsets, records, strict=True):
        fields = record.split("\t")
        expected = [f"read{start}", "0", "chr1", str(start + 1), "60", "100M"]
        assert fields[:6] == expected, record
        assert {"NM:i:0", "AS:i:100", "MD:Z:100"} <= set(fields[11:]), record


if __name__ == "__main__":
    test_mem2_contig_start(Path(sys.argv[2]), sys.argv[1])
