"""#3088 real damaged BAM/CRAM and read(2) failures, with bounded children.

Arguments: binary, smoke reference, smoke BAM, weights, shim, samtools, new dir.
--baseline records old false successes instead of requiring rejection.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path


def main() -> None:
    binary, ref, reads, weights, shim, samtools, output = sys.argv[1:8]
    if sys.argv[8:] not in ([], ["--baseline"]):
        raise ValueError("only optional --baseline is supported")
    baseline = bool(sys.argv[8:])
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    data = Path(reads).read_bytes()
    blocks = []
    offset = 0
    while offset < len(data):
        blocks.append(offset)
        offset += struct.unpack_from("<H", data, offset + 16)[0] + 1
    damaged_at = blocks[len(blocks) // 3]
    corrupt = bytearray(data)
    corrupt[damaged_at + 20] ^= 0xFF
    for name, content in (("corrupt", corrupt), ("truncated", data[: damaged_at + 30])):
        path = root / f"{name}.bam"
        path.write_bytes(content)
        shutil.copyfile(reads + ".bai", str(path) + ".bai")
    cram = root / "reads.cram"
    subprocess.run(
        [samtools, "view", "-C", "-T", ref, "-o", str(cram), reads],
        check=True,
        timeout=120,
    )
    subprocess.run([samtools, "index", str(cram)], check=True, timeout=120)
    damaged_cram = root / "truncated.cram"
    damaged_cram.write_bytes(cram.read_bytes()[: cram.stat().st_size // 2])
    shutil.copyfile(str(cram) + ".crai", str(damaged_cram) + ".crai")
    eof_cram = root / "damaged-eof.cram"
    eof_cram.write_bytes(damaged_cram.read_bytes() + cram.read_bytes()[-38:])
    shutil.copyfile(str(cram) + ".crai", str(eof_cram) + ".crai")
    for name, source in (("healthy", cram), ("damaged", eof_cram)):
        dest = root / f"run-{name}"
        dest.mkdir()
        vcf = dest / "calls.vcf"
        with (dest / "run.log").open("wb") as log:
            run = subprocess.run(
                [
                    binary,
                    "run",
                    "--model_type=WGS",
                    f"--ref={ref}",
                    f"--reads={source}",
                    f"--checkpoint={weights}/wgs.dvw",
                    f"--small_model_path={weights}/wgs_small_weights",
                    f"--output_vcf={vcf}",
                    f"--intermediate_results_dir={dest / 'inter'}",
                    "--num_shards=2",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=120,
                check=False,
            )
        print(f"run-{name}: exit {run.returncode}", flush=True)
        if name == "healthy":
            run.check_returncode()
            assert (
                sum(not row.startswith("#") for row in vcf.read_text().splitlines())
                == 18
            )
        elif not baseline:
            assert run.returncode != 0, "native run accepted an internally damaged CRAM"
            assert str(source) in (dest / "run.log").read_text()
            assert not vcf.exists(), "ran postprocessing after a failed CRAM read"
    results = []
    controls: dict[int, set[str]] = {}
    for threads in (1, 2):
        for fault, source in (
            ("control", Path(reads)),
            ("cram-control", cram),
            ("corrupt", root / "corrupt.bam"),
            ("truncated", root / "truncated.bam"),
            ("eio", Path(reads)),
            ("cram-truncated", damaged_cram),
            ("cram-eof", eof_cram),
        ):
            dest = root / f"{fault}-{threads}"
            dest.mkdir()
            env = dict(os.environ)
            if fault == "eio":
                env.update(
                    LD_PRELOAD=str(Path(shim).resolve()),
                    WGSE_TEST_FAIL_INPUT=str(source.resolve()),
                    WGSE_TEST_INPUT_OFFSET=str(damaged_at),
                )
            quick = subprocess.run(
                [samtools, "quickcheck", "-v", str(source)],
                capture_output=True,
                timeout=120,
                check=False,
            )
            args = [
                binary,
                "make_examples",
                f"--ref={ref}",
                f"--reads={source}",
                f"--examples={dest / 'examples.tfrecord'}",
                f"--small_model={weights}/wgs_small_weights",
                f"--small_model_cvo_outfile={dest / 'small.tfrecord'}",
                f"--gvcf={dest / 'gvcf.tfrecord'}",
                f"--threads={threads}",
                "--realigner_enabled=true",
                "--small_model_snp_gq_threshold=0",
                "--small_model_indel_gq_threshold=0",
            ]
            with (dest / "stage.log").open("wb") as log:
                child = subprocess.run(
                    args,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=120,
                    check=False,
                )
            calls: set[str] = set()
            if child.returncode == 0:
                with (dest / "post.log").open("wb") as log:
                    subprocess.run(
                        [
                            binary,
                            "postprocess_variants",
                            f"--ref={ref}",
                            "--infile="
                            + ",".join(
                                str(p) for p in sorted(dest.glob("small.tfrecord*"))
                            ),
                            f"--output_vcf_outfile={dest / 'calls.vcf'}",
                        ],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=120,
                        check=True,
                    )
                calls = {
                    line
                    for line in (dest / "calls.vcf").read_text().splitlines()
                    if not line.startswith("#")
                }
            if fault == "control":
                assert child.returncode == 0 and len(calls) == 18
                controls[threads] = calls
            elif fault == "cram-control":
                assert child.returncode == 0 and calls == controls[threads]
            text = (dest / "stage.log").read_text()
            if fault == "eio":
                assert "INJECTED_INPUT_EIO" in text
            result = {
                "case": fault,
                "threads": threads,
                "exit": child.returncode,
                "quickcheck": quick.returncode,
                "calls": len(calls),
                "missing": sorted(controls[threads] - calls)
                if child.returncode == 0
                else [],
            }
            results.append(result)
            print(result, flush=True)
            (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
            if baseline and fault in ("cram-truncated", "cram-eof"):
                assert child.returncode == 0 and not calls, result
            if fault == "cram-eof":
                assert quick.returncode == 0, result
            if not baseline and fault not in ("control", "cram-control"):
                assert child.returncode != 0, result
                assert str(source) in text and "region" in text, text

    broken_ref = root / "truncated.fa"
    broken_ref.write_bytes(Path(ref).read_bytes()[: Path(ref).stat().st_size // 3])
    shutil.copyfile(ref + ".fai", str(broken_ref) + ".fai")
    for name, source, reference, trio in (
        ("trio-control", Path(reads), Path(ref), True),
        ("trio-cram-eof", eof_cram, Path(ref), True),
        ("fasta-truncated", Path(reads), broken_ref, False),
    ):
        dest = root / name
        dest.mkdir()
        args = [
            binary,
            "make_examples",
            f"--ref={reference}",
            f"--reads={source}",
            f"--examples={dest / 'examples.tfrecord'}",
            "--small_model=",
            "--realigner_enabled=true",
            "--threads=1",
        ]
        if trio:
            args += [
                f"--reads_parent1={reads}",
                f"--reads_parent2={reads}",
                "--sample_name=child",
                "--sample_name_parent1=parent1",
                "--sample_name_parent2=parent2",
                f"--examples_parent1={dest / 'parent1.tfrecord'}",
                f"--examples_parent2={dest / 'parent2.tfrecord'}",
            ]
        with (dest / "stage.log").open("wb") as log:
            child = subprocess.run(
                args, stdout=log, stderr=subprocess.STDOUT, timeout=120, check=False
            )
        results.append({"case": name, "exit": child.returncode})
        print(results[-1], flush=True)
        (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
        if name == "trio-control":
            assert child.returncode == 0
        elif not baseline:
            assert child.returncode != 0
            text = (dest / "stage.log").read_text()
            assert str(source if trio else reference) in text and "region" in text


if __name__ == "__main__":
    main()
