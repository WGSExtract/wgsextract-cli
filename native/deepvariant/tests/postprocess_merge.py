"""Compare old/new gVCF merging on overlapping calls and reference-only contigs.

Arguments: baseline, candidate, wgse_postprocess_merge_fixture, new output dir.
Run the two binaries on the same shards (deliberately out of contig/site order).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

# Pre-0015 output on this exact fixture; keep old/new equality as well.
EXPECTED_SHA256 = {
    "calls.vcf": "58c7200b66900e91fec110db8e362e28278cbec67353b07a2c642b22101dd094",
    "calls.g.vcf": "3b39e74b74ac952b4d28c37db00f69ac06f76d2c7dc00790b2f236f007a453a7",
}


def main() -> None:
    baseline, candidate, fixture, directory = sys.argv[1:]
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    subprocess.run([fixture, str(root)], check=True)
    for name, binary in (("baseline", baseline), ("candidate", candidate)):
        destination = root / name
        destination.mkdir()
        with (destination / "stage.log").open("wb") as log:
            subprocess.run(
                [
                    binary,
                    "postprocess_variants",
                    f"--infile={root / 'cvo-0.tfrecord'},{root / 'cvo-1.tfrecord'}",
                    f"--ref={root / 'ref.fa'}",
                    f"--output_vcf_outfile={destination / 'calls.vcf'}",
                    f"--gvcf_outfile={destination / 'calls.g.vcf'}",
                    f"--nonvariant_site_tfrecord_path={root / 'nv.tfrecord'}",
                    "--haploid_contigs=chrX",
                    "--par_regions_bed=",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                check=True,
            )
    hashes = {}
    for name in ("calls.vcf", "calls.g.vcf"):
        old = (root / "baseline" / name).read_bytes()
        new = (root / "candidate" / name).read_bytes()
        if old != new:
            raise AssertionError(f"{name}: old/new bytes differ")
        hashes[name] = hashlib.sha256(new).hexdigest()
    if hashes != EXPECTED_SHA256:
        raise AssertionError(f"fixture output changed: {hashes}")
    rows = [
        row.split("\t")
        for row in (root / "candidate/calls.g.vcf").read_text().splitlines()
        if not row.startswith("#")
    ]
    contigs = list(dict.fromkeys(row[0] for row in rows))
    if contigs != ["chr1", "chr2", "chr3", "chrX"]:
        raise AssertionError(f"missing or misordered contigs: {contigs}")
    if not any(row[0] == "chr2" and "END=100" in row[7] for row in rows):
        raise AssertionError("reference-only contig lost its block")
    vcf = [
        row.split("\t")
        for row in (root / "candidate/calls.vcf").read_text().splitlines()
        if not row.startswith("#")
    ]
    if not any(row[0] == "chr3" and row[4] == "C,G" for row in vcf):
        raise AssertionError("multiallelic site missing")
    if not any(row[0] == "chrX" and row[9].split(":")[0] == "1/1" for row in vcf):
        raise AssertionError("haploid contig call missing (diploid VCF encoding)")
    (root / "outputs.sha256.json").write_text(json.dumps(hashes, indent=2) + "\n")
    print(hashes)


if __name__ == "__main__":
    main()
