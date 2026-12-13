"""Reassemble the enforced Linux selection and observed results across pytest jobs."""

import argparse
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts.ci_test_shards import Shard

RECEIPT_FILES = ("pytest.xml", "gate.json", "outcome")


def _clear_output(output: Path) -> None:
    for name in RECEIPT_FILES:
        (output / name).unlink(missing_ok=True)


def combine(shards: list[Shard], reports: Path, output: Path) -> bool:
    """Reassemble shard evidence into one receipt input directory.

    Raises ValueError on an invalid shard matrix or selector decision.
    On incomplete shard artifact evidence (such as a missing shard report or
    unreadable shard-exit-status), emits a warning, omits the receipt, and
    returns False instead of raising or publishing a partial receipt.
    """
    modes = {shard["gate"] for shard in shards}
    if len(modes) != 1 or "" in modes:
        raise ValueError("Linux pytest shards must share one nonempty selector mode")
    (mode,) = modes

    selected: set[str] = set()
    labels: list[str] = []
    for shard in shards:
        label = shard["label"]
        if not re.fullmatch(r"all|shard-[23]", label) or label in labels:
            raise ValueError("Invalid Linux shard matrix")
        paths = set(json.loads(shard["selection"]))
        if selected & paths:
            raise ValueError("Linux pytest shards overlap")
        selected.update(paths)
        labels.append(label)

    suites = ET.Element("testsuites")
    outcome = "success"
    incomplete: list[str] = []
    for label in labels:
        directory = reports / f"tests-ubuntu-{label}"
        try:
            status = int(
                (directory / "shard-exit-status").read_text(encoding="utf-8").strip()
            )
        except (OSError, ValueError):
            incomplete.append(f"{label} (missing or unreadable shard-exit-status)")
            continue
        if status != 0:
            outcome = "failure"
        junit = directory / "pytest.xml"
        if junit.is_file():
            try:
                suites.extend(ET.parse(junit).iter("testsuite"))
            except (ET.ParseError, OSError):
                incomplete.append(f"{label} (unreadable pytest.xml)")

    if incomplete:
        _clear_output(output)
        detail = ", ".join(incomplete)
        print(
            "::warning::Omitting Linux selection receipt due to incomplete "
            f"shard evidence: {detail}."
        )
        return False

    output.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suites).write(output / "pytest.xml", encoding="utf-8")
    (output / "gate.json").write_text(
        json.dumps({"mode": mode, "selection": sorted(selected)}) + "\n",
        encoding="utf-8",
    )
    (output / "outcome").write_text(outcome + "\n", encoding="utf-8")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=json.loads, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    combine(args.matrix, args.reports, args.output)


if __name__ == "__main__":
    main()
