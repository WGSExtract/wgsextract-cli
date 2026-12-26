"""Regression for #3084: small-CVO/gVCF shard IO must not lose records silently.

Arguments: binary, reference, BAM, small-model weights, fail_output_write.so,
new output directory. Use the deterministic smoke.sh input (no inference).
The shim fails real write(2) or close(2), never TFRecordWriter itself.
"""

from __future__ import annotations

import gzip
import json
import os
import struct
import subprocess
import sys
from pathlib import Path


def record_count(path: Path) -> int:
    count = 0
    with gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb") as stream:
        while header := stream.read(12):
            if len(header) != 12:
                raise AssertionError(f"partial header: {path}")
            size = struct.unpack("<Q", header[:8])[0]
            if len(stream.read(size + 4)) != size + 4:
                raise AssertionError(f"partial record: {path}")
            count += 1
    return count


def count_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.wgse-count")


def write_count(path: Path, records: int | None = None) -> None:
    """Give a hand-made input the count that its writer would have (#3087)."""
    records = record_count(path) if records is None else records
    count_path(path).write_text(f"{records} {path.stat().st_size}\n")


def main() -> None:
    binary, reference, reads, weights, shim, output = sys.argv[1:7]
    if sys.argv[7:] not in ([], ["--large"]):
        raise ValueError("only optional --large is supported")
    large = bool(sys.argv[7:])
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    results = []
    failures = []
    for writer, fault in (
        ("small", "control"),
        ("small", "write"),
        ("small", "close"),
        ("gvcf", "write"),
        ("gvcf", "close"),
        ("small", "prefix"),
        ("gvcf", "prefix"),
    ):
        destination = root / f"{writer}-{fault}"
        destination.mkdir()
        env = dict(os.environ)
        if fault != "control":
            env["LD_PRELOAD"] = str(Path(shim).resolve())
            env["WGSE_TEST_FAIL_OUTPUT"] = str(destination / f"{writer}.tfrecord")
            if fault == "prefix":
                env["WGSE_TEST_RECORD_PREFIX"] = "1"
            if fault == "close":
                env["WGSE_TEST_FAIL_CLOSE"] = "1"
        with (destination / "stage.log").open("wb") as log:
            child = subprocess.run(
                [
                    binary,
                    "make_examples",
                    f"--ref={reference}",
                    f"--reads={reads}",
                    f"--examples={destination / 'examples.tfrecord'}",
                    f"--small_model={weights}",
                    f"--small_model_cvo_outfile={destination / 'small.tfrecord'}",
                    f"--gvcf={destination / 'gvcf.tfrecord'}",
                    "--threads=1",
                    "--small_model_snp_gq_threshold=0",
                    "--small_model_indel_gq_threshold=0",
                ],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=120,
            )
        text = (destination / "stage.log").read_text()
        injections = text.count("INJECTED_ONE_")
        counts: dict[str, int | str] = {}
        for name in ("small", "gvcf"):
            try:
                counts[name] = record_count(destination / f"{name}.tfrecord")
            except (OSError, AssertionError) as exc:
                counts[name] = str(exc)
        results.append(
            {
                "writer": writer,
                "fault": fault,
                "exit": child.returncode,
                "injections": injections,
                "records": counts,
            }
        )
        if fault == "control":
            if child.returncode or not all(
                isinstance(n, int) and n > 0 for n in counts.values()
            ):
                raise AssertionError(f"invalid control: {results[-1]}")
            if large and any(
                (destination / f"{name}.tfrecord").stat().st_size <= 1024 * 1024
                for name in counts
            ):
                raise AssertionError("both control shards must exceed 1 MiB")
        elif injections != 1 or child.returncode == 0:
            failures.append(f"{writer}-{fault}")
        if fault == "prefix" and counts[writer] != 1:
            raise AssertionError("partial fault must leave exactly one complete record")
        print(results[-1], flush=True)
    (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    if failures:
        raise AssertionError(f"make_examples ignored shard IO failures: {failures}")


if __name__ == "__main__":
    main()
