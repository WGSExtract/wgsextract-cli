"""Exercise somatic panel lookups with the multi-contig merge fixture.

Arguments: native binary, wgse_postprocess_merge_fixture, new output directory.
Requires bgzip and tabix on PATH.
"""

from __future__ import annotations

import gzip
import struct
import subprocess
import sys
from pathlib import Path


def panel(path: Path, case: str) -> None:
    # Place the chrX record beyond the block read while opening the header.
    header = "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100>\n"
    if case != "absent":
        header += "##contig=<ID=chrX,length=100>\n"
    text = header + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    text += "chr1\t1\t.\tA\tG\t.\tPASS\t.\n" * 4000
    if case not in ("absent", "empty"):
        text += "chrX\t21\t.\tA\tT\t.\tPASS\t.\n"
    with path.open("wb") as stream:
        subprocess.run(
            ["bgzip", "-c"], input=text.encode(), stdout=stream, check=True, timeout=30
        )
    if case != "unindexed":
        subprocess.run(["tabix", "-p", "vcf", str(path)], check=True, timeout=30)
    if case == "corrupt":
        data = bytearray(path.read_bytes())
        offset = 0
        while offset < len(data):
            end = offset + struct.unpack_from("<H", data, offset + 16)[0] + 1
            if b"chrX\t21\t" in gzip.decompress(data[offset:end]):
                data[end - 8] ^= 1  # BGZF checksum, leaving the index intact.
                break
            offset = end
        else:
            raise AssertionError("missing chrX block")
        path.write_bytes(data)


def main() -> None:
    binary, fixture, directory = sys.argv[1:]
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    subprocess.run([fixture, str(root)], check=True, timeout=30)
    failures = []
    for case in ("match", "absent", "empty", "unindexed", "corrupt"):
        pon = root / f"{case}.vcf.gz"
        panel(pon, case)
        output = root / f"{case}.calls.vcf"
        child = subprocess.run(
            [
                binary,
                "postprocess_variants",
                "--process_somatic=true",
                f"--pon_filtering={pon}",
                f"--ref={root / 'ref.fa'}",
                f"--infile={root / 'cvo-0.tfrecord'},{root / 'cvo-1.tfrecord'}",
                f"--output_vcf_outfile={output}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
            check=False,
        )
        (root / f"{case}.log").write_bytes(child.stdout)
        print(f"{case}: exit {child.returncode}", flush=True)
        if case in ("unindexed", "corrupt"):
            action = "query" if case == "unindexed" else "read"
            log = child.stdout.decode(errors="replace")
            if (
                not child.returncode
                or f"Cannot {action} {pon} region chrX:20-21" not in log
                or "postprocess_variants done:" in log
            ):
                failures.append(case)
        else:
            child.check_returncode()
            filters = [
                row.split("\t")[6]
                for row in output.read_text().splitlines()
                if row.startswith("chrX\t21\t")
            ]
            expected = "PON" if case == "match" else "PASS"
            if filters != [expected]:
                raise AssertionError(f"{case}: expected {expected}, got {filters}")
    if failures:
        raise AssertionError(f"unreported PON lookup errors: {failures}")


if __name__ == "__main__":
    main()
