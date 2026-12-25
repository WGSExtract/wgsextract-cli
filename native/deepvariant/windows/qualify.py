"""Run the three CPU WGS stages and compare complete public chr20 record bodies."""

import argparse
import gzip
import hashlib
import json
import shlex
import subprocess
from collections.abc import Iterator
from itertools import groupby
from pathlib import Path

REGIONS = {
    "pilot": "chr20:10000000-10200000",
    "slice": "chr20:10000000-20000000",
    "full": "chr20:1-64444167",
}


def check_weights(weights: Path) -> None:
    manifest = Path(__file__).resolve().parents[1] / "weights-sha256.txt"
    files = 0
    for line in manifest.read_text().splitlines():
        expected, name = line.split()
        if name.startswith("wgs"):
            with (weights / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"WGS checksum mismatch: {name}")
            files += 1
    if files != 7:
        raise ValueError("Incomplete WGS manifest")


def positions(path: Path) -> Iterator[tuple[int, list[str]]]:
    digest = hashlib.sha256()
    count = 0
    last = 0
    with gzip.open(path, "rb") as stream:
        records = (row for row in stream if not row.startswith(b"#"))
        for pos, group in groupby(records, key=lambda row: int(row.split(b"\t", 2)[1])):
            if pos <= last:
                raise ValueError(f"Unsorted calls in {path}")
            last = pos
            lines = []
            for row in group:
                if not row.startswith(b"chr20\t"):
                    raise ValueError(f"Not chr20: {path}")
                digest.update(row)
                count += 1
                lines.append(row.decode("utf-8"))
            yield pos, lines
    if not count:
        raise ValueError(f"No records: {path}")
    print(path, count, digest.hexdigest(), flush=True)


def compare(reference: Path, actual: Path, report: Path) -> int:
    left, right = positions(reference), positions(actual)
    a, b = next(left, None), next(right, None)
    changes = 0
    with report.open("x", encoding="utf-8") as out:
        while a or b:
            pos = min(item[0] for item in (a, b) if item)
            before, after = [], []
            if a and a[0] == pos:
                before, a = a[1], next(left, None)
            if b and b[0] == pos:
                after, b = b[1], next(right, None)
            if before != after:
                changes += 1
                print(
                    json.dumps({"pos": pos, "left": before, "right": after}), file=out
                )
    print(report, "changed positions", changes, flush=True)
    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("exe", "reads", "ref", "weights", "out", "reference"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--region", choices=REGIONS, required=True)
    args = parser.parse_args()
    check_weights(args.weights)
    exe = args.exe.resolve()
    out = args.out.resolve()
    (out / "inter").mkdir(parents=True)
    command = [
        str(exe),
        "run",
        "--model_type=WGS",
        "--inference_backend=cpu",
        "--num_shards=3",
        "--batch_size=256",
        "--dry_run=true",
        f"--reads={args.reads.resolve().as_posix()}",
        f"--ref={args.ref.resolve().as_posix()}",
        f"--checkpoint={args.weights.resolve().as_posix()}/wgs.dvw",
        f"--small_model_path={args.weights.resolve().as_posix()}/wgs_small_weights",
        f"--regions={REGIONS[args.region]}",
        "--intermediate_results_dir=inter",
        "--output_vcf=calls.vcf.gz",
        "--output_gvcf=calls.g.vcf.gz",
    ]
    plan = subprocess.check_output(command, cwd=out, text=True, encoding="utf-8")
    (out / "plan.txt").write_text(plan, encoding="utf-8")
    parts = plan.split("***** Running the command:*****\n")[1:]
    stages = [shlex.split(part.splitlines()[0]) for part in parts]
    if [s[1] for s in stages] != [
        "make_examples",
        "call_variants",
        "postprocess_variants",
    ]:
        raise ValueError(f"Unexpected plan: {plan}")
    if "--inference_backend=cpu" not in stages[1]:
        raise ValueError("Plan does not force CPU")
    for stage in stages:
        print(stage[1], flush=True)
        with (out / f"{stage[1]}.log").open("xb") as log:
            subprocess.run(
                [exe, *stage[1:]], cwd=out, stdout=log, stderr=log, check=True
            )
    changes = sum(
        compare(args.reference / name, out / name, out / f"{name}.jsonl")
        for name in ("calls.vcf.gz", "calls.g.vcf.gz")
    )
    return int(changes != 0)


if __name__ == "__main__":
    raise SystemExit(main())
