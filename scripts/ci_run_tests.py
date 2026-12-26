"""Pass a validated PR selection to test-ci without shell interpolation."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_impact_results import file_results  # noqa: E402
from scripts.ci_test_cache import (  # noqa: E402
    Fingerprint,
    Manifest,
    fingerprint,
    skip_summary,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def test_targets(selection: str, *, task_name: str = "test-ci") -> list[str] | None:
    if selection == "all":
        return None
    targets = json.loads(selection)
    if not isinstance(targets, list) or not all(
        isinstance(target, str)
        and target.startswith("tests/")
        and target.endswith(".py")
        and ".." not in Path(target).parts
        and Path(target).is_file()
        for target in targets
    ):
        raise ValueError("Selection must contain existing repository test files")
    manifest = Path(__file__).resolve().parents[1] / "pixi.toml"
    task = tomllib.loads(manifest.read_text(encoding="utf-8"))["feature"]["dev"][
        "tasks"
    ][task_name]
    words = shlex.split(task if isinstance(task, str) else task["cmd"])
    ignored: set[str] = set()
    patterns: set[str] = set()
    for index, word in enumerate(words):
        option, _, value = word.partition("=")
        if option not in {"--ignore", "--ignore-glob"}:
            continue
        value = value or words[index + 1]
        (ignored if option == "--ignore" else patterns).add(value.rstrip("/"))
    return [
        target
        for target in targets
        if not any(target == path or target.startswith(path + "/") for path in ignored)
        and not any(fnmatch.fnmatchcase(target, pattern) for pattern in patterns)
    ]


def apply_cache(
    targets: list[str] | None,
    job: str,
    sources: dict[str, Path],
    summary: Path | None,
    *,
    task_name: str = "test-ci",
) -> tuple[list[str] | None, Fingerprint, dict[str, str]]:
    """Drop test files whose exact dependency hash already passed (#915).

    Returns the remaining targets (None for the unfiltered suite), the
    fingerprint and each skipped file with the sources it passed in.
    """
    current = fingerprint(job)
    hashes = current.hashes
    candidates = (
        targets
        if targets is not None
        else test_targets(json.dumps(sorted(hashes)), task_name=task_name)
    )
    assert candidates is not None
    manifests = {label: Manifest.load(path) for label, path in sources.items()}
    skipped = {}
    for test in candidates:
        found = [
            label
            for label, manifest in manifests.items()
            if test in hashes and manifest.passed_with(hashes[test], current.names)
        ]
        if found:
            skipped[test] = ", ".join(found)
    report = skip_summary(candidates, skipped, hashes)
    print(report)
    if summary is not None:
        with summary.open("a", encoding="utf-8") as stream:
            stream.write(report)
    if targets is None and not skipped:
        return None, current, {}
    remaining = [test for test in candidates if test not in skipped]
    return remaining, current, skipped


def verified_passed_tests(junit: Path, candidates: list[str]) -> list[str]:
    """Return candidate files with >= 1 passing test and no failures or skips."""
    results, unmapped = file_results(junit, set(candidates))
    if unmapped:
        raise ValueError(f"{unmapped} pytest results could not be mapped")
    return sorted(
        path
        for path, result in results.items()
        if result["passed"] and not (result["failed"] or result["skipped"])
    )


# A crashed xdist worker can lose tests of files that show no failure, and a
# session fixture's teardown error names the last file, not the one at fault.
_UNATTRIBUTED_FAILURES = ("crashed while running", "failed on teardown with")


def _failures_name_their_files(options: list[str], junit: Path) -> bool:
    """Whether a pytest session that exited 1 failed only in the files it reports.

    Interruptions, collection errors and tests/conftest.py's session guards exit
    with other codes. Stop-early options don't, but leave tests unrun.
    """
    if any(
        option.startswith(("--exitfirst", "--maxfail", "--stepwise", "--sw"))
        or re.fullmatch(r"-[a-z]*x[a-z]*", option)
        for option in options
    ):
        return False
    try:
        report = junit.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return not any(message in report for message in _UNATTRIBUTED_FAILURES)


def _pytest_junit_path(options: list[str]) -> Path | None:
    for index, option in enumerate(options):
        if option.startswith("--junitxml="):
            value = option.partition("=")[2]
            return Path(value) if value else None
        if option == "--junitxml" and index + 1 < len(options):
            return Path(options[index + 1])
    return None


def record_passes(
    manifest_path: Path,
    tests: list[str],
    current: Fingerprint,
    *,
    junit: Path | None = None,
    cached: Iterable[str] = (),
) -> None:
    """Add passing hashes; write only when new, so unchanged caches aren't resaved.

    When ``junit`` is supplied, ``tests`` are treated as newly executed files
    and filtered through JUnit XML verification so skipped or 0-test files are
    never stamped into the cache. Previously verified cache hits can be carried
    over via ``cached``.
    """
    verified = list(cached)
    if junit is not None:
        if tests:
            try:
                verified.extend(verified_passed_tests(junit, tests))
            except (OSError, ValueError, ET.ParseError) as error:
                print(
                    f"Cannot verify executed test passes ({error}); "
                    "skipping cache update for executed files."
                )
    else:
        verified.extend(tests)
    manifest = Manifest.load(manifest_path)
    hashes = {current.hashes[test] for test in verified if test in current.hashes}
    if hashes and manifest.record(hashes, current.names, datetime.now(timezone.utc)):
        manifest.save(manifest_path)
        # Outside the cached directory: tells the workflow to save a new entry.
        directory = manifest_path.parent
        directory.with_name(directory.name + ".updated").touch()


def write_scope(path: Path, ran: list[str], skipped: dict[str, str]) -> None:
    """Record which test files run here and where the skipped ones passed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"ran": sorted(ran), "skipped": dict(sorted(skipped.items()))}
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def record_executed(
    output: Path, junit: Path, candidates: list[str], current: Fingerprint
) -> None:
    """Share only verified passing files, not files omitted by pytest itself."""
    try:
        passed = {
            current.hashes[path]
            for path in verified_passed_tests(junit, candidates)
            if path in current.hashes
        }
        if passed:
            manifest = Manifest()
            manifest.record(passed, current.names, datetime.now(timezone.utc))
            manifest.save(output)
    except (OSError, ValueError, ET.ParseError) as error:
        print(f"Cannot share verified merge-group passes ({error}); main runs all.")


def local_test_selection(base: str) -> str:
    """Select committed, staged, unstaged and untracked changes from the branch base."""
    from scripts.ci_select_tests import ci_test_targets, select_tests

    merge_base = subprocess.check_output(
        ["git", "merge-base", base, "HEAD"], text=True, encoding="utf-8"
    ).strip()
    changed = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", merge_base, "--"]
    )
    untracked = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"]
    )
    paths = sorted(set((changed + untracked).decode("utf-8").split("\0")) - {""})
    selected = select_tests(paths, repository=Path.cwd())
    if isinstance(selected, str):
        return selected
    return json.dumps(
        sorted(set(selected) | set(ci_test_targets(paths, repository=Path.cwd())))
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--selection", default="all")
    selection.add_argument(
        "--diff-base",
        help="Select local changes (including uncommitted files) from this base.",
    )
    parser.add_argument(
        "--cache-job",
        help="Partition identity (OS, tier, shard, flags) for dependency hashes.",
    )
    parser.add_argument(
        "--cache-read",
        action="append",
        default=[],
        metavar="LABEL=MANIFEST",
        help="Skip test files whose exact hash is in this passed-hash manifest.",
    )
    parser.add_argument(
        "--cache-record",
        type=Path,
        help="After a passing run, add its JUnit-verified passing test hashes to "
        "this manifest; DIR.updated marks a manifest DIR that learned new hashes.",
    )
    parser.add_argument(
        "--cache-junit",
        type=Path,
        help="JUnit XML report used to verify executed files for --cache-record "
        "(defaults to --junitxml in pytest args or out/pytest.xml).",
    )
    parser.add_argument(
        "--cache-record-failed-run",
        action="store_true",
        help="Also record the JUnit-verified passing files of a run in which "
        "other files failed, unless the failure may belong to another file.",
    )
    parser.add_argument(
        "--record-executed",
        type=Path,
        nargs=2,
        metavar=("MANIFEST", "JUNIT"),
        help="After a passing run, share only the test files verified by "
        "the pytest JUnit report for a later run of the same commit.",
    )
    parser.add_argument(
        "--scope",
        type=Path,
        help="Write JSON listing the test files run here and the skipped ones.",
    )
    parser.add_argument("--summary", type=Path, help="Append the cache report here.")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    needs_job = (
        args.cache_read,
        args.cache_record,
        args.cache_junit,
        args.record_executed,
        args.scope,
        args.summary,
    )
    if any(needs_job) and not args.cache_job:
        parser.error(
            "--cache-read, --cache-record, --cache-junit, --record-executed, "
            "--scope and --summary need --cache-job"
        )
    task_name = "test" if args.diff_base else "test-ci"
    targets = test_targets(
        local_test_selection(args.diff_base) if args.diff_base else args.selection,
        task_name=task_name,
    )
    current: Fingerprint | None = None
    skipped: dict[str, str] = {}
    if args.cache_job and targets != []:
        sources = dict(source.split("=", 1) for source in args.cache_read)
        targets, current, skipped = apply_cache(
            targets,
            args.cache_job,
            {label: Path(path) for label, path in sources.items()},
            args.summary,
            task_name=task_name,
        )
    if args.scope is not None:
        ran = targets
        if ran is None and current is not None:
            ran = (
                test_targets(json.dumps(sorted(current.hashes)), task_name=task_name)
                or []
            )
        write_scope(args.scope, ran or [], skipped)
    if current is not None and targets == []:
        print("Every selected test file already passed with these inputs.")
        if args.cache_record:
            record_passes(args.cache_record, list(skipped), current)
        return
    if targets == []:
        print("No affected tests; skipping pytest.")
        return
    options = args.pytest_args
    if options[:1] == ["--"]:
        options = options[1:]
    cache_junit = (
        args.cache_junit or _pytest_junit_path(options) or Path("out/pytest.xml")
    )
    if args.cache_record:
        cache_junit.unlink(missing_ok=True)
    if args.record_executed:
        args.record_executed[1].unlink(missing_ok=True)
    if args.diff_base:
        Path("out").mkdir(exist_ok=True)
        options = [
            "-n",
            "logical",
            "--dist",
            "loadgroup",
            "--junitxml=out/pytest.xml",
            "--durations=60",
            "--basetemp=out/pytest-tmp",
            *options,
        ]
    result = subprocess.run(
        ["pixi", "run", "--no-install", task_name, *options, *(targets or [])]
    )
    # A sparse selection may contain no tests in this tier/hash shard.
    passed = result.returncode == 0 or result.returncode == 5 and targets is not None
    partial = (
        args.cache_record_failed_run
        and result.returncode == 1
        and _failures_name_their_files(options, cache_junit)
    )
    if (passed or partial) and current is not None:
        ran = targets
        if ran is None:
            ran = (
                test_targets(json.dumps(sorted(current.hashes)), task_name=task_name)
                or []
            )
        if args.cache_record:
            if result.returncode in {0, 1}:
                record_passes(
                    args.cache_record,
                    ran,
                    current,
                    junit=cache_junit,
                    cached=list(skipped),
                )
            elif skipped:
                record_passes(args.cache_record, list(skipped), current)
        if args.record_executed and result.returncode == 0:
            output, junit = args.record_executed
            record_executed(output, junit, ran, current)
    if result.returncode == 5 and targets is not None:
        print("No affected tests in this CI partition.")
        return
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
