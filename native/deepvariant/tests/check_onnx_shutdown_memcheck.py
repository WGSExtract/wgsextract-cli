"""Check the lifetime fixture's report for #3166, not for a clean driver report."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


def check_report(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "Memcheck, a memory error detector" in text, "not a Memcheck report"
    assert "ERROR SUMMARY:" in text, "incomplete Memcheck report"
    assert "Predictions and scoped destruction complete" in text, (
        "lifetime fixture did not finish its predictions"
    )
    assert "Process terminating with default action" not in text, (
        "lifetime fixture terminated on a signal"
    )
    text = re.sub(r"^==\d+== ?", "", text, flags=re.M)
    contexts = [
        part
        for part in text.split("\n\n")
        if "CUDA_Provider::Shutdown" in part
        and "inside a block" in part
        and "free'd" in part
    ]
    assert not contexts, (
        "ONNX provider shutdown accessed freed KernelRegistry memory "
        f"({len(contexts)} contexts)"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    check_report(args.report)
    print("PASS: no freed KernelRegistry access during ONNX provider shutdown")
    print(
        "This checks the named lifetime defect, not a globally clean Memcheck result."
    )


if __name__ == "__main__":
    main()
