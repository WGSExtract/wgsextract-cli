"""Compare gVCF postprocess memory and bytes, without rerunning inference.

Run under agent-coord on Linux. Arguments: baseline binary, candidate binary,
wgse_postprocess_fixture binary, empty output directory. The fixture target is
built explicitly in the patched port. Both output formats must be byte-identical;
the candidate must use less than half the baseline's peak RSS on 24 contigs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def run_measured(command: list[str], log: Path) -> int:
    """Return this child's peak RSS in KiB (Linux), not prior children's peaks."""
    with log.open("wb") as stream:
        with subprocess.Popen(
            command, stdout=stream, stderr=subprocess.STDOUT
        ) as child:
            _, status, usage = os.wait4(child.pid, 0)
            child.returncode = os.waitstatus_to_exitcode(status)
            if child.returncode:
                raise subprocess.CalledProcessError(child.returncode, command)
    return int(usage.ru_maxrss)


def main() -> None:
    baseline, candidate, fixture, directory = sys.argv[1:]
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    subprocess.run([fixture, str(root)], check=True)
    peaks = {}
    for name, binary in (("baseline", baseline), ("candidate", candidate)):
        destination = root / name
        destination.mkdir()
        peaks[name] = run_measured(
            [
                binary,
                "postprocess_variants",
                f"--infile={root / 'cvo.tfrecord'}",
                f"--ref={root / 'ref.fa'}",
                f"--output_vcf_outfile={destination / 'calls.vcf'}",
                f"--gvcf_outfile={destination / 'calls.g.vcf'}",
                f"--nonvariant_site_tfrecord_path={root / 'nv.tfrecord'}",
            ],
            destination / "stage.log",
        )
        (destination / "rss.txt").write_text(f"{peaks[name]}\n")
    for name in ("calls.vcf", "calls.g.vcf"):
        # cmp streams the files rather than counting their bytes in test RSS.
        subprocess.run(
            ["cmp", root / "baseline" / name, root / "candidate" / name], check=True
        )
        with (root / "candidate" / name).open() as stream:
            count = sum(not line.startswith("#") for line in stream)
        if count != 24 * 30000:
            raise AssertionError(f"{name}: expected 720000 records, got {count}")
    (root / "memory.json").write_text(json.dumps(peaks, indent=2) + "\n")
    print(peaks, flush=True)
    if peaks["candidate"] > 256 * 1024:
        raise AssertionError("gVCF postprocess exceeded the 256 MiB fixture ceiling")
    if peaks["candidate"] * 2 >= peaks["baseline"]:
        raise AssertionError("gVCF postprocess retained whole-genome variant memory")


if __name__ == "__main__":
    main()
