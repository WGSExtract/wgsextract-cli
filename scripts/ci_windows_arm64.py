"""Run the CLI suite on native Windows ARM64 with already qualified packages."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlencode

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_github import ArtifactApi, gh_api_bytes, gh_api_object  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
# Everything a package build or its qualification reads.
PACKAGE_INPUTS = (
    "LICENSE",
    ".github/actions/setup-pixi/",
    ".github/actions/setup-vcpkg-arm64/",
    ".github/workflows/windows_arm64.yml",
    "native/bwa-mem3/",
    "native/tests/test_mem2_contig_start.py",
    "packaging/windows/",
    "packaging/windows-arm64/",
    "scripts/audit_windows_arm64.ps1",
    "scripts/qualify_windows_arm64_process.ps1",
    "scripts/restore_pixi_hashes.py",
    "src/wgsextract_cli/core/windows_arm64.py",
    "src/wgsextract_cli/core/windows_native_paths.py",
)
# Test tools are installed after the packages, so changing them needs no rebuild.
TEST_TOOLS = "packaging/windows-arm64/python313-dev-wheels."


class Skip(TypedDict):
    test: str
    reason: str


def is_package_input(path: str) -> bool:
    return (
        not path.endswith(".md")
        and not path.startswith(TEST_TOOLS)
        and any(
            path.startswith(entry) if entry.endswith("/") else path == entry
            for entry in PACKAGE_INPUTS
        )
    )


def package_artifact(repository: Path = ROOT) -> str:
    """Name the package set after the committed files it is built from."""
    listing = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", "HEAD"], cwd=repository
    ).decode("utf-8")
    entries = [
        entry
        for entry in listing.split("\0")
        if entry and is_package_input(entry.partition("\t")[2])
    ]
    if not entries:
        raise ValueError("This commit has no Windows ARM64 package inputs")
    digest = hashlib.sha256("\0".join(entries).encode("utf-8")).hexdigest()
    return f"windows-arm64-packages-{digest[:32]}"


def find_packages(repository: str, artifact: str, api: ArtifactApi) -> int | None:
    """Return the newest run of this repository that published ``artifact``.

    The pipeline job uploads it only after its checks pass. A fork's pull
    request can choose any artifact name, so its runs never count.
    """
    query = urlencode({"name": artifact, "per_page": 100})
    response = gh_api_object(api, f"repos/{repository}/actions/artifacts?{query}")
    runs = [
        int(run["id"])
        for item in response["artifacts"]
        if item["name"] == artifact
        and not item["expired"]
        and (run := item.get("workflow_run"))
        and run["repository_id"] == run["head_repository_id"]
    ]
    return max(runs, default=None)


def pytest_command(selection: str) -> list[str] | None:
    """Turn the ``test-ci`` task into a command for this interpreter.

    Pixi has no Windows ARM64 environment to run the task in yet.
    """
    from scripts.ci_run_tests import test_targets

    targets = test_targets(selection)
    if targets == []:
        return None
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    words = shlex.split(manifest["feature"]["dev"]["tasks"]["test-ci"])
    if words.count("pytest") != 1:
        raise ValueError("The test-ci task must run pytest exactly once")
    options = words[words.index("pytest") + 1 :]
    return [sys.executable, "-m", "pytest", *options, *(targets or [])]


def junit_outcomes(junit: Path) -> tuple[Counter[str], list[Skip]]:
    counts: Counter[str] = Counter()
    skips: list[Skip] = []
    for case in ET.parse(junit).iter("testcase"):
        tags = {child.tag for child in case}
        outcome = next(
            (tag for tag in ("failure", "error", "skipped") if tag in tags), "passed"
        )
        counts[outcome] += 1
        if outcome == "skipped":
            skipped = case.find("skipped")
            assert skipped is not None
            reason = " ".join(skipped.get("message", "").split())
            skips.append(
                {
                    "test": f"{case.get('classname', '')}::{case.get('name', '')}",
                    "reason": reason or "no reason given",
                }
            )
    return counts, skips


def receipt(junit: Path, architecture: Path, output: Path, summary: Path) -> None:
    """Record outcomes, every skip and the audited programs; reject weak evidence."""
    counts, skips = junit_outcomes(junit)
    audit = json.loads(architecture.read_text(encoding="utf-8-sig"))
    machines = Counter(row["machine"] for row in audit["files"])
    record = {"counts": counts, "pe_machines": machines, "skips": skips}
    output.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    lines = [
        "### Native Windows ARM64 tests",
        "",
        ", ".join(f"{count:,} {name}" for name, count in sorted(counts.items())),
        "",
        "PE machine types in the test environment: "
        + ", ".join(f"{name} ({count:,})" for name, count in sorted(machines.items())),
        "",
        "| Skipped | Reason |",
        "| ---: | --- |",
    ]
    for reason, count in Counter(skip["reason"] for skip in skips).most_common():
        lines.append(f"| {count:,} | {re.sub('[|<>`]', ' ', reason)[:200]} |")
    with summary.open("a", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    if set(machines) != {"AA64"} or audit["failures"]:
        raise SystemExit("The test environment contains programs that are not ARM64")
    if not counts["passed"]:
        raise SystemExit("No test passed; this is not evidence for Windows ARM64")


def run_tests(selection: str) -> int:
    from wgsextract_cli.core.windows_arm64 import (
        IMAGE_FILE_MACHINE_ARM64,
        native_windows_python_machine,
    )

    if native_windows_python_machine() != IMAGE_FILE_MACHINE_ARM64:
        raise SystemExit("Run this with native Windows ARM64 Python")
    os.chdir(ROOT)
    command = pytest_command(selection)
    if command is None:
        print("No affected tests; skipping pytest.")
        return 0
    Path("out").mkdir(exist_ok=True)
    return subprocess.run(command, check=False).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    packages = commands.add_parser("packages", help="Name the package set.")
    packages.add_argument("--repository", help="Also find a run that published it.")
    packages.add_argument("--github-output", type=Path, required=True)
    run = commands.add_parser("run", help="Run the selected tests.")
    # A long file list can outgrow a Windows command line once quoted.
    run.add_argument("--selection", default=os.environ.get("TEST_SELECTION") or "all")
    report = commands.add_parser("receipt", help="Record what ran and what did not.")
    for name in ("junit", "architecture", "output", "summary"):
        report.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        return run_tests(args.selection)
    if args.command == "receipt":
        receipt(args.junit, args.architecture, args.output, args.summary)
        return 0
    artifact = package_artifact()
    text = f"packages={artifact}\n"
    if args.repository:
        found = find_packages(args.repository, artifact, gh_api_bytes)
        text += f"packages_run={found or ''}\nbuild_packages={str(not found).lower()}\n"
    print(text, end="")
    with args.github_output.open("a", encoding="utf-8") as stream:
        stream.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
