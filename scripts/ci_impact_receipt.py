"""Publish the enforced Linux PR selection and observed pytest results."""

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts.ci_impact_results import Result, file_results
from scripts.ci_impact_shadow import lane_tests, parse_selection
from scripts.maintainer_git import git_text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", required=True)
    parser.add_argument("--gate-decision", type=Path, required=True)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--outcome", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()

    tree = git_text("rev-parse", "HEAD").strip()
    tests = lane_tests(Path.cwd(), tree)

    def selected(value: object) -> set[str]:
        targets = parse_selection(value)
        return tests if targets == "all" else tests.intersection(targets)

    legacy = selected(args.legacy if args.legacy == "all" else json.loads(args.legacy))
    effective = legacy
    mode = "legacy"
    if args.gate_decision.exists():
        try:
            decision = json.loads(args.gate_decision.read_text(encoding="utf-8"))
            if (
                not isinstance(decision, dict)
                or not isinstance(decision.get("mode"), str)
                or not decision["mode"]
            ):
                raise ValueError("invalid mode")
            effective = selected(decision.get("selection"))
            mode = decision["mode"]
        except (OSError, ValueError):
            mode = "unknown-invalid-decision"

    results: dict[str, Result] = {}
    unmapped = 0
    evidence = "No regular pytest JUnit (not run, cache-only, or interrupted)."
    if args.junit.is_file():
        try:
            results, unmapped = file_results(args.junit, tests)
            evidence = "Local pytest JUnit receipt."
        except (ET.ParseError, OSError, ValueError):
            evidence = "Pytest JUnit receipt is incomplete or invalid."

    report = {
        "schema": 2,
        "run_id": args.run_id,
        "attempt": args.attempt,
        "pr_head": git_text("rev-parse", "HEAD^2").strip(),
        "tested_tree": tree,
        "tested_base": git_text("rev-parse", "HEAD^1").strip(),
        "tested_git_tree": git_text("rev-parse", "HEAD^{tree}").strip(),
        "legacy_selected": sorted(legacy),
        "effective_selected": sorted(effective),
        "gate_mode": mode,
        "actual_results": results,
        "unmapped_cases": unmapped,
        "run_outcome": args.outcome,
        "receipt": evidence,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    observed = sum(bool(row["passed"] or row["failed"]) for row in results.values())
    with args.summary.open("a", encoding="utf-8") as stream:
        print("### Linux x64 test selection receipt", file=stream)
        if mode == "unknown-invalid-decision":
            print("Enforced selector unknown: showing legacy selection.", file=stream)
        else:
            print(f"Enforced selector: {mode} ({len(effective)} files).", file=stream)
        print(
            f"Legacy: {len(legacy)} files. Observed: {observed} files with "
            f"pass/fail results. Unmapped JUnit cases: {unmapped}. {evidence}",
            file=stream,
        )


if __name__ == "__main__":
    main()
