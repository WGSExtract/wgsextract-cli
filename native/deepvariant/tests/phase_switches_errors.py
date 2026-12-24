"""#3084 phase-switch writer and native readback regression.

Arguments: Merger fixture, native binary, control CVO, reference, fault shim,
new output directory. No inference. Each child is limited to 30 seconds.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def main() -> None:
    fixture, binary, cvo, ref, shim, output = sys.argv[1:]
    root = Path(output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    for name, groups in (("small", 3), ("large", 3000)):
        with (root / f"{name}-00000-of-00001.tsv").open("w") as stream:
            stream.write("fragment_name\tphase\tregion_order\n")
            for region in range(1, groups + 1):
                for read in ("r1", "r2"):
                    stream.write(f"{read}\t{2 if region % 2 == 0 else 1}\t{region}\n")
    failures = []
    results = []
    for case in (
        "control",
        "open",
        "write",
        "close",
        "large-write",
        "readback-control",
        "readback-cut",
    ):
        target = root / ("absent/switches.tsv" if case == "open" else f"{case}.tsv")
        spec = str(root / ("large@1.tsv" if case == "large-write" else "small@1.tsv"))
        env = dict(os.environ)
        if case in ("write", "close", "large-write", "readback-cut"):
            env.update(
                LD_PRELOAD=str(Path(shim).resolve()), WGSE_TEST_FAIL_OUTPUT=str(target)
            )
            if case == "close":
                env["WGSE_TEST_FAIL_CLOSE"] = "1"
            if case == "readback-cut":
                env["WGSE_TEST_TRUNCATE_BYTES"] = "6"
        if case.startswith("readback"):
            args = [
                binary,
                "postprocess_variants",
                f"--infile={cvo}",
                f"--ref={ref}",
                f"--output_vcf_outfile={root / (case + '.vcf')}",
                f"--phased_reads_input_path={spec}",
                f"--phased_reads_switches_output_path={target}",
            ]
        else:
            args = [fixture, spec, str(target)]
        with (root / f"{case}.log").open("wb") as log:
            child = subprocess.run(
                args,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=30,
                check=False,
            )
        text = (root / f"{case}.log").read_text()
        injections = text.count("INJECTED_ONE_") + text.count("TRUNCATED_COMPLETE_LINE")
        rows = len(target.read_text().splitlines()) if target.exists() else 0
        results.append(
            {
                "case": case,
                "exit": child.returncode,
                "injections": injections,
                "rows": rows,
            }
        )
        if case in ("control", "readback-control"):
            if child.returncode or rows != 3:
                raise AssertionError(f"invalid phase control: {results[-1]}")
        elif child.returncode == 0 or (case != "open" and injections != 1):
            failures.append(case)
        if case == "readback-cut" and rows != 2:
            raise AssertionError("readback fault must remove exactly one complete line")
        if (
            case == "large-write"
            and child.returncode
            and "Cannot write phase switches" not in text
        ):
            raise AssertionError("large case must reach the row-write check")
        print(results[-1], flush=True)
    (root / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    if failures:
        raise AssertionError(f"ignored phase-switch IO failures: {failures}")


if __name__ == "__main__":
    main()
