"""Linux release regression for persistent and pre-I/O VCF record failures.

Arguments: binary, generated memory-fixture directory, fail_vcf_write.so,
new output directory. Compile the shim with cc -shared -fPIC ... -ldl.
Uses only the fixture's first 2,000 CVOs, without inference or a model.
"""

from __future__ import annotations

import gzip
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from make_examples_write_errors import write_count


def main() -> None:
    binary, fixture_arg, shim, output = sys.argv[1:]
    fixture = Path(fixture_arg).resolve()
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    for name in ("ref.fa", "ref.fa.fai", "nv.tfrecord"):
        shutil.copyfile(fixture / name, root / name)
    with (fixture / "cvo.tfrecord").open("rb") as source:
        with (root / "cvo.tfrecord").open("wb") as target:
            for _ in range(2000):
                header = source.read(12)
                size = struct.unpack("<Q", header[:8])[0]
                target.write(header + source.read(size + 4))
    write_count(root / "cvo.tfrecord")
    write_count(root / "nv.tfrecord")
    command = [
        binary,
        "postprocess_variants",
        f"--infile={root / 'cvo.tfrecord'}",
        f"--ref={root / 'ref.fa'}",
    ]
    for mode, suffix in (
        ("vcf", ".vcf"),
        ("gvcf", ".vcf"),
        ("vcf", ".vcf.gz"),
        ("gvcf", ".vcf.gz"),
    ):
        for failure in ("control", "full", "transient"):
            name = f"{mode}-{failure}{suffix}"
            vcf = root / name
            if failure == "full":
                vcf.symlink_to("/dev/full")
            args = [*command, f"--output_vcf_outfile={vcf}"]
            if mode == "gvcf":
                args += [
                    f"--gvcf_outfile={root / ('g-' + name)}",
                    f"--nonvariant_site_tfrecord_path={root / 'nv.tfrecord'}",
                ]
            env = dict(os.environ)
            if failure == "transient":
                env["LD_PRELOAD"] = str(Path(shim).resolve())
            with (root / f"{name}.log").open("wb") as log:
                result = subprocess.run(
                    args, env=env, stdout=log, stderr=subprocess.STDOUT, check=False
                )
            text = (root / f"{name}.log").read_text()
            if failure == "control":
                if result.returncode:
                    raise AssertionError(f"{name}: control failed")
                with (
                    gzip.open(vcf, "rt") if suffix.endswith("gz") else vcf.open()
                ) as stream:
                    count = sum(not line.startswith("#") for line in stream)
                if count != 2000:
                    raise AssertionError(f"{name}: {count} records instead of 2000")
            elif failure == "transient" and (
                "INJECTED_VCF_WRITE_EINVAL" not in text
                or "bcf_write call failed" not in text
            ):
                raise AssertionError(f"{name}: missing injected VCF write failure")
            elif not result.returncode or "postprocess_variants done:" in text:
                raise AssertionError(f"{name}: did not stop on VCF write failure")
            print(f"{name}: exit {result.returncode}", flush=True)


if __name__ == "__main__":
    main()
