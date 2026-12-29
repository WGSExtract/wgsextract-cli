"""#3166 installed-package exit-status regression (BAM/CRAM, CPU/fallback/CUDA).

Use the reference/BAM from smoke.sh and a separate qualified CPU binary.
Without --cuda this also runs on CPU-only hosts. Outputs stay in a new directory.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
from pathlib import Path


def vcf_body(path: Path) -> list[str]:
    with gzip.open(path, "rt") as stream:
        return [line for line in stream if not line.startswith("#")]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "cpu_binary", "ref", "bam", "weights", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--cuda", action="store_true")
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    root: Path = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    cram = root / "reads.cram"
    subprocess.run(
        ["samtools", "view", "-C", "-T", str(args.ref), "-o", str(cram), str(args.bam)],
        check=True,
        timeout=60,
    )
    subprocess.run(["samtools", "index", str(cram)], check=True, timeout=60)
    results = []
    failures = []

    def run(name: str, binary: Path, reads: Path, small: bool, backend: str) -> Path:
        output = root / name
        output.mkdir()
        env = dict(os.environ)
        if backend == "fallback":
            env["CUDA_VISIBLE_DEVICES"] = ""
        selected = "auto" if backend == "fallback" else backend
        checkpoint = args.weights.resolve() / "wgs.dvw"
        if not small:
            # An empty small_model_path still auto-discovers sibling weights.
            # Keep the checkpoint's spelling in this isolated directory (do not
            # resolve the symlink) so all 18 candidates reach the big model.
            isolated = output / "wgs.dvw"
            isolated.symlink_to(checkpoint)
            checkpoint = isolated
        command = [
            str(binary.resolve()),
            "run",
            "--model_type=WGS",
            f"--ref={args.ref.resolve()}",
            f"--reads={reads.resolve()}",
            f"--checkpoint={checkpoint}",
            f"--small_model_path={args.weights.resolve() / 'wgs_small_weights' if small else ''}",
            f"--inference_backend={selected}",
            "--batch_size=4",
            "--num_shards=2",
            f"--output_vcf={output / 'calls.vcf.gz'}",
            f"--output_gvcf={output / 'calls.g.vcf.gz'}",
            f"--intermediate_results_dir={output / 'inter'}",
        ]
        with (output / "run.log").open("wb") as log:
            try:
                child = subprocess.run(
                    command,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                    timeout=180,
                )
                status: int | str = child.returncode
            except subprocess.TimeoutExpired:
                status = "timeout"
        text = (output / "run.log").read_text()
        expected = (
            " on CUDA (" if backend in ("cuda", "auto") and args.cuda else " on CPU"
        )
        passed = status == 0 and "Done. VCF:" in text and expected in text
        if not small:
            passed = passed and "call_variants done: 18 examples" in text
        results.append({"case": name, "exit": status, "passed": passed})
        if not passed:
            failures.append(name)
        (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
        print(results[-1], flush=True)
        return output

    backends = ["cpu", "fallback"] + (["auto", "cuda"] if args.cuda else [])
    for small in (True, False):
        kind = "small" if small else "big"
        control = run(f"{kind}-reference", args.cpu_binary, args.bam, small, "cpu")
        if not results[-1]["passed"]:
            raise AssertionError(f"CPU reference failed: {results[-1]}")
        reference = {
            name: vcf_body(control / name)
            for name in ("calls.vcf.gz", "calls.g.vcf.gz")
        }
        assert len(reference["calls.vcf.gz"]) == 18, (
            "reference must contain all planted sites"
        )
        for reads in (args.bam, cram):
            for backend in backends:
                for repetition in range(args.repeats):
                    name = f"{kind}-{reads.suffix[1:]}-{backend}-{repetition}"
                    output = run(name, args.binary, reads, small, backend)
                    if not results[-1]["passed"]:
                        continue
                    for filename, expected in reference.items():
                        if vcf_body(output / filename) != expected:
                            failures.append(
                                f"{name}/{filename}: differs from CPU reference"
                            )
    assert not failures, f"ONNX shutdown/output regression failed: {failures}"


if __name__ == "__main__":
    main()
