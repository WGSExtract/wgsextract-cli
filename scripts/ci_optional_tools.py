"""Run selected cheap optional-tool integrations without accepting skips."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]

# Keep the synthetic fixtures; these suites require no downloaded sample data.
SUITES = {
    "tests/test_contamination.py": ("verifybamid2", ""),
    "tests/test_vcf_callers.py": ("freebayes", "freebayes"),
    "tests/test_typing_str_long_reads.py": ("LongTR", ""),
    "tests/test_methylation.py": (
        "modkit",
        "test_real_modkit_gives_the_same_calls_from_cram_as_from_bam or "
        "test_cram_without_region_matches_bam_and_skips_empty_contigs",
    ),
    "tests/test_methylation_regions.py": (
        "modkit",
        "haplotypes_use_common_cpgs or cram_parquet_preserves_absent_haplotype or "
        "phase_ambiguity_withholds_delta or untagged_alignment_names_the_missing_hp_tags",
    ),
    "tests/test_genotyping_commands.py": (
        "ExpansionHunter",
        "test_str_on_hg19_says_notch2nlc_is_unavailable",
    ),
}


def selected_suites(selection: str) -> list[str]:
    if selection == "all" or not selection:
        return list(SUITES)
    targets = json.loads(selection)
    if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
        raise ValueError("Selection must be a JSON list of test files or all")
    return [test for test in SUITES if test in targets]


def routed_suites(
    paths: list[str], selection: list[str] | str, *, repository: Path = ROOT
) -> list[str]:
    """Workflow/runner edits exercise their own fixtures, not the OS matrix."""
    if any(
        path
        in {
            ".github/workflows/optional_tools.yml",
            ".github/workflows/pr_ci.yml",
            ".github/workflows/ubuntu_ci.yml",
            ".github/actions/setup-pixi/action.yml",
            "scripts/ci_optional_tools.py",
            "scripts/ci_changes.py",
        }
        for path in paths
    ):
        candidates = list(SUITES)
    else:
        candidates = selected_suites(
            selection if isinstance(selection, str) else json.dumps(selection)
        )
    return [test for test in candidates if (repository / test).is_file()]


def require_executed(report: Path) -> None:
    cases = list(ET.parse(report).iter("testcase"))
    if not cases or any(case.find("skipped") is not None for case in cases):
        raise ValueError(f"Optional-tool tests did not all run: {report}")
    if any(
        case.find("failure") is not None or case.find("error") is not None
        for case in cases
    ):
        raise ValueError(f"Optional-tool tests failed: {report}")
    print(f"{report}: {len(cases)} tests ran, zero skipped")


def _pytest_prefix() -> list[str]:
    """Use the active Python when it has pytest; otherwise resolve the dev env.

    scripts/ci_certify.py runs this helper inside Pixi's default environment,
    which omits pytest. Prefer the sibling dev interpreter directly to avoid
    spawning nested `pixi run` wrappers when dev is already installed.
    """
    if importlib.util.find_spec("pytest") is not None:
        return [sys.executable, "-m", "pytest"]
    relative = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    candidates: list[Path] = [ROOT / ".pixi" / "envs" / "dev" / relative]
    for exe_path in (Path(sys.executable).resolve(), Path(sys.executable)):
        for parent in exe_path.parents:
            if parent.name == "envs":
                candidate = parent / "dev" / relative
                if candidate not in candidates:
                    candidates.insert(0, candidate)
                break
    for candidate in candidates:
        if candidate.is_file():
            return [str(candidate), "-m", "pytest"]
    return ["pixi", "run", "--no-install", "-e", "dev", "python", "-m", "pytest"]


def _run_suite(
    test: str, expression: str, out: Path, pytest_prefix: list[str]
) -> tuple[str, Path, subprocess.CompletedProcess[str]]:
    report = out / f"{Path(test).stem}.xml"
    invocation = [
        *pytest_prefix,
        test,
        "-p",
        "no:randomly",
        "-rs",
        "-o",
        "addopts=",
        f"--basetemp={out / Path(test).stem}",
        f"--junitxml={report}",
    ]
    if expression:
        invocation += ["-k", expression]
    completed = subprocess.run(
        invocation,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return test, report, completed


def main() -> None:
    from wgsextract_cli.core.dependencies import get_tool_path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", default="all")
    parser.add_argument("--output", type=Path, default=Path("out/optional-tools"))
    args = parser.parse_args()
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    tests = selected_suites(args.selection)
    for test in tests:
        (out / f"{Path(test).stem}.xml").unlink(missing_ok=True)
    # Fail before launching any pytest process when a required binary is missing.
    plans: list[tuple[str, str]] = []
    for test in tests:
        tool, expression = SUITES[test]
        command = get_tool_path(tool)
        if not command:
            raise ValueError(f"Required optional CI tool missing: {tool}")
        # VerifyBamID2's --version exits 255. Actual execution below validates
        # the binary and its shared libraries instead of a generic version flag.
        print(f"Required {tool}: {shlex.split(command)[0]}", flush=True)
        plans.append((test, expression))
    if not plans:
        return
    pytest_prefix = _pytest_prefix()
    workers = min(len(plans), max(1, os.cpu_count() or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_run_suite, test, expression, out, pytest_prefix)
            for test, expression in plans
        ]
        results = [future.result() for future in futures]
    first_failure: subprocess.CompletedProcess[str] | None = None
    for test, report, completed in results:
        print(f"::group::{test}", flush=True)
        if completed.stdout:
            sys.stdout.write(completed.stdout)
            sys.stdout.flush()
        if completed.stderr:
            sys.stderr.write(completed.stderr)
            sys.stderr.flush()
        print("::endgroup::", flush=True)
        if completed.returncode != 0:
            if first_failure is None:
                first_failure = completed
        else:
            require_executed(report)
    if first_failure is not None:
        raise subprocess.CalledProcessError(
            first_failure.returncode,
            first_failure.args,
            output=first_failure.stdout,
            stderr=first_failure.stderr,
        )


if __name__ == "__main__":
    main()
