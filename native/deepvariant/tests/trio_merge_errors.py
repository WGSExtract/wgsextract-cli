"""#3084 regression for the exact trio merge helper, without model inference.

Arguments: wgse_trio_merge_test (or pre-fix reference), CVO input, fault shim,
new output directory. Empty shards are valid; missing shards are not.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

from make_examples_write_errors import count_path, record_count, write_count


def main() -> None:
    binary, source, shim, output = sys.argv[1:]
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    original = Path(source).read_bytes()
    end = struct.unpack("<Q", original[:8])[0] + 16
    end += struct.unpack("<Q", original[end : end + 8])[0] + 16
    (root / "first").write_bytes(original[:end])
    (root / "empty").touch()
    (root / "rest").write_bytes(original[end:])
    for name in ("first", "empty", "rest"):
        write_count(root / name)
    count_path(root).touch()  # The read case must reach read(2).
    results = []
    failures = []
    for fault in ("control", "write", "close", "prefix", "missing", "read"):
        destination = root / f"{fault}.tfrecord"
        inputs = [root / "first", root / "empty", root / "rest"]
        if fault == "missing":
            inputs[1] = root / "missing"
        if fault == "read":
            inputs[1] = root  # read(2) on a directory fails with EISDIR
        env = dict(os.environ)
        if fault in ("write", "close", "prefix"):
            env.update(
                LD_PRELOAD=str(Path(shim).resolve()),
                WGSE_TEST_FAIL_OUTPUT=str(destination),
            )
            if fault == "close":
                env["WGSE_TEST_FAIL_CLOSE"] = "1"
            if fault == "prefix":
                env["WGSE_TEST_RECORD_PREFIX"] = "1"
        with (root / f"{fault}.log").open("wb") as log:
            child = subprocess.run(
                [binary, str(destination), *map(str, inputs)],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=10,
                check=False,
            )
        log = (root / f"{fault}.log").read_text()
        injections = log.count("INJECTED_ONE_")
        try:
            count: int | str = record_count(destination)
        except (OSError, AssertionError) as exc:
            count = str(exc)
        results.append(
            {
                "case": fault,
                "exit": child.returncode,
                "injections": injections,
                "records": count,
            }
        )
        if fault == "control":
            if child.returncode or destination.read_bytes() != original:
                raise AssertionError("merge control bytes/order differ")
        elif fault == "prefix" and (
            count != 1 or "WROTE_COMPLETE_RECORD_PREFIX" not in log
        ):
            raise AssertionError("no complete record prefix before ENOSPC")
        elif child.returncode == 0 or (
            fault in ("write", "close", "prefix") and injections != 1
        ):
            failures.append(fault)
        print(results[-1], flush=True)
    (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    if failures:
        raise AssertionError(f"ignored trio merge IO failures: {failures}")


if __name__ == "__main__":
    main()
