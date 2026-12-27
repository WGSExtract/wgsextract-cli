"""#3084 examples/inference IO regression; every child has a bounded timeout.

Arguments: binary, smoke reference, smoke BAM, weights dir, fault shim, new dir.
Controls send all 18 planted SNPs through the big model (CPU, batch 4).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from make_examples_write_errors import record_count


def main() -> None:
    binary, ref, reads, weights, shim, output = sys.argv[1:]
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    results = []
    failed = []

    def run(name: str, args: list[str], target: Path, fault: str = "") -> None:
        env = dict(os.environ)
        if fault:
            env.update(
                LD_PRELOAD=str(Path(shim).resolve()), WGSE_TEST_FAIL_OUTPUT=str(target)
            )
            if fault == "close":
                env["WGSE_TEST_FAIL_CLOSE"] = "1"
            if fault == "prefix":
                env["WGSE_TEST_RECORD_PREFIX"] = "1"
        with (root / f"{name}.log").open("wb") as log:
            child = subprocess.run(
                [binary, *args],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=120,
                check=False,
            )
        text = (root / f"{name}.log").read_text()
        injections = text.count("INJECTED_ONE_")
        try:
            count: int | str = record_count(target)
        except (OSError, EOFError, AssertionError) as exc:
            count = str(exc)
        results.append(
            {
                "case": name,
                "exit": child.returncode,
                "injections": injections,
                "records": count,
            }
        )
        print(results[-1], flush=True)
        if not fault:
            if child.returncode or count != 18:
                raise AssertionError(f"invalid control: {results[-1]}")
        elif injections != 1 or child.returncode == 0:
            failed.append(name)
        if fault == "prefix" and count != 1:
            raise AssertionError(
                f"fault did not leave exactly one record: {results[-1]}"
            )
        (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")

    def examples(
        name: str, suffix: str, fault: str = "", threads: int = 1, trio: bool = False
    ) -> Path:
        target = root / f"{name}{suffix}"
        args = [
            "make_examples",
            f"--ref={ref}",
            f"--reads={reads}",
            f"--examples={target}",
            "--small_model=",
            f"--threads={threads}",
        ]
        if threads == 2:
            target = Path(str(target) + "-00000-of-00002")
        if trio:
            args += [
                f"--reads_parent1={reads}",
                f"--reads_parent2={reads}",
                "--sample_name=child",
                "--sample_name_parent1=parent1",
                "--sample_name_parent2=parent2",
                f"--examples_parent1={root / (name + '-parent1.tfrecord')}",
                f"--examples_parent2={root / (name + '-parent2.tfrecord')}",
            ]
        run(name, args, target, fault)
        return target

    control = examples("examples-control", ".tfrecord.gz")
    examples("examples-repeat", ".tfrecord.gz")
    raw = examples("examples-raw-control", ".tfrecord")
    if raw.stat().st_size <= 1024 * 1024:
        raise AssertionError("fixture must exceed the writer's 1 MiB buffer")
    examples("examples-gzip-write", ".tfrecord.gz", "write")
    examples("examples-gzip-close", ".tfrecord.gz", "close")
    examples("examples-add-write", ".tfrecord", "write")
    examples("examples-partial", ".tfrecord", "prefix")
    examples("examples-threads", ".tfrecord", "close", threads=2)
    examples("examples-trio", ".tfrecord.gz", "close", trio=True)
    for fault in ("", "write", "close", "prefix"):
        name = f"cvo-{fault or 'control'}"
        target = root / f"{name}.tfrecord"
        run(
            name,
            [
                "call_variants",
                f"--examples={control}",
                f"--outfile={target}",
                f"--checkpoint={Path(weights) / 'wgs.dvw'}",
                "--inference_backend=cpu",
                "--batch_size=4",
            ],
            target,
            fault,
        )
    if failed:
        raise AssertionError(f"ignored pipeline IO failures: {failed}")


if __name__ == "__main__":
    main()
