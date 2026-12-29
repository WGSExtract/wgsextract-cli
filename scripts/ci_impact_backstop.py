"""Attribute daily Linux selector misses from reproducible nightly failures."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from scripts.ci_github import GitHub, gh_api_bytes
from scripts.ci_impact_results import file_results
from scripts.ci_issues import IssueReports
from scripts.ci_test_dependencies import test_module_paths
from scripts.maintainer_git import git_text

SHA = re.compile(r"[0-9a-f]{40}")
TEST = re.compile(
    r"tests/(?:[A-Za-z0-9_]+/)*(?:test_[A-Za-z0-9_]+|[A-Za-z0-9_]+_test)\.py"
)


def failing_targets(junit: Path, files: set[str]) -> dict[str, dict[str, str]]:
    """Keep the exact parameterized cases where xUnit exposes their node IDs."""
    targets: dict[str, dict[str, str]] = {}
    modules = {file.removesuffix(".py").replace("/", "."): file for file in files}
    for case in ET.parse(junit).iter("testcase"):
        error = case.find("error")
        failure = error if error is not None else case.find("failure")
        if failure is None:
            continue
        detail = (failure.text or "").strip().splitlines()
        last_error = next(
            (
                line.strip()
                for line in reversed(detail)
                if line.lstrip().startswith("E ")
            ),
            "",
        )
        signature = " ".join(
            (failure.tag + " " + failure.get("message", "") + " " + last_error).split()
        )
        if error is not None and error.get("message") == "collection failure":
            if file := modules.get(case.get("name", "")):
                targets.setdefault(file, {})[file] = signature
            continue
        name = case.get("name", "")
        classname = case.get("classname", "")
        if ".tests." in classname:
            classname = "tests." + classname.split(".tests.", 1)[1]
        if not name or "\n" in name or "\r" in name:
            continue
        prefix = classname
        while prefix:
            if file := modules.get(prefix):
                suffix = classname[len(prefix) :].lstrip(".").replace(".", "::")
                target = "::".join(part for part in (file, suffix, name) if part)
                targets.setdefault(file, {})[target] = signature
                break
            prefix = prefix.rpartition(".")[0]
    return targets


def first_bad(
    commits: list[str], rerun: Callable[[str], str]
) -> tuple[str | None, str]:
    """Scan in order: a fix followed by a regression defeats binary search."""
    for commit in commits:
        verdict = rerun(commit)
        if verdict == "pass":
            continue
        if verdict != "fail":
            return None, f"unverifiable result at {commit}"
        if rerun(commit) != "fail":
            return None, f"non-reproducible result at {commit}"
        return commit, "reproduced"
    return None, "not reproduced"


def verified_omission(
    receipt: dict[str, Any], tree: str, head: str, test: str, run: int
) -> bool:
    effective = receipt.get("effective_selected")
    if not (
        receipt.get("run_id") == run
        and receipt.get("pr_head") == head
        and receipt.get("tested_git_tree") == tree
        and receipt.get("run_outcome") == "success"
        and receipt.get("gate_mode") == "symbol"
        and isinstance(effective, list)
        and test not in effective
    ):
        return False
    if receipt.get("schema") == 1:
        return test in receipt.get("actual_selected", ()) and test in receipt.get(
            "variants", {}
        ).get("symbol", {}).get("omitted", ())
    legacy = receipt.get("legacy_selected")
    return receipt.get("schema") == 2 and isinstance(legacy, list) and test in legacy


def git(root: Path, *args: str) -> str:
    return git_text(*args, cwd=root).strip()


def green_nightly(gh: GitHub, root: Path, run: int, head: str) -> str | None:
    runs = [
        candidate
        for event in ("schedule", "workflow_dispatch")
        for candidate in gh.api(
            "GET",
            f"actions/workflows/ubuntu_ci.yml/runs?event={event}&branch=main&per_page=15",
        )["workflow_runs"]
    ]
    ancestry = set(git(root, "rev-list", "--first-parent", head).splitlines())
    for candidate in sorted(runs, key=lambda row: row["id"], reverse=True):
        sha = candidate["head_sha"]
        if candidate["id"] >= run or sha not in ancestry or sha == head:
            continue
        jobs = gh.pages(
            f"actions/runs/{int(candidate['id'])}/jobs?filter=latest", "jobs"
        )
        for job in jobs:
            passed = {
                step["name"]
                for step in job.get("steps", ())
                if step["conclusion"] == "success"
            }
            if (
                job["name"] == "test-ubuntu / all"
                and "Run Tests" in passed
                and (
                    candidate["event"] == "schedule"
                    # Older dispatches ran pytest but did not collect observations.
                    or "Export Linux test observations" in passed
                )
            ):
                return str(sha)
    return None


def replay(
    root: Path,
    workspace: Path,
    sha: str,
    test: str,
    node: str,
    signature: str,
    real_stand_ins: bool = False,
) -> str:
    """Use the already prepared local tools; never install historical inputs."""
    if not SHA.fullmatch(sha) or not TEST.fullmatch(test):
        return "unknown"
    worktree = workspace / "tree"
    junit = workspace / "replay.xml"
    junit.unlink(missing_ok=True)
    try:
        git(root, "worktree", "add", "--detach", str(worktree), sha)
    except subprocess.CalledProcessError:
        print(f"{test}: could not check out {sha} for replay")
        return "unknown"
    try:
        if not (worktree / test).is_file() or any(
            (worktree / name).read_bytes() != (root / name).read_bytes()
            for name in ("pixi.lock", "pixi.toml", "pyproject.toml")
        ):
            return "unknown"
        for name in ("reference", ".pixi"):
            prepared = root / name
            historical = worktree / name
            if prepared.is_dir() and not historical.exists():
                historical.symlink_to(prepared, target_is_directory=True)
        env = os.environ.copy()
        env.pop("GH_TOKEN", None)
        env["PYTHONPATH"] = os.pathsep.join(
            map(str, (worktree, worktree / "src", worktree / "tests"))
        )
        with (workspace / "replay.log").open("a", encoding="utf-8") as log:
            log.write(f"\n{sha} {test}\n")
            log.flush()
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        "-n",
                        "0",
                        "--basetemp=out/replay",
                        f"--junitxml={junit}",
                        *(["--real-stand-ins"] if real_stand_ins else []),
                        node,
                    ],
                    cwd=worktree,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=360,
                )
            except subprocess.TimeoutExpired:
                return "unknown"
        if proc.returncode not in {0, 1, 2} or not junit.is_file():
            return "unknown"
        results, unmapped = file_results(junit, {test})
        row = results.get(test)
        if row is None or unmapped:
            return "unknown"
        if proc.returncode in {1, 2} and row["failed"]:
            found = failing_targets(junit, {test}).get(test, {}).get(node)
            return "fail" if found == signature else "unknown"
        return (
            "pass"
            if proc.returncode == 0 and row["passed"] and not row["skipped"]
            else "unknown"
        )
    except (ET.ParseError, OSError, ValueError):
        return "unknown"
    finally:
        try:
            git(root, "worktree", "remove", "--force", str(worktree))
        except subprocess.CalledProcessError:
            print(f"{test}: could not remove replay worktree for {sha}")


def receipt_from_run(gh: GitHub, run: int) -> dict[str, Any]:
    artifacts = gh.api(
        "GET", f"actions/runs/{run}/artifacts?name=test-selection-shadow"
    )
    found = [a for a in artifacts["artifacts"] if not a["expired"]]
    if len(found) != 1 or found[0]["size_in_bytes"] > 2_000_000:
        return {}
    artifact = int(found[0]["id"])
    try:
        binary = gh_api_bytes(f"repos/{gh.repository}/actions/artifacts/{artifact}/zip")
    except (OSError, subprocess.SubprocessError):
        return {}
    with zipfile.ZipFile(io.BytesIO(binary)) as archive:
        entry = archive.getinfo("test-selection-shadow.json")
        if entry.file_size > 4_000_000:
            return {}
        data = json.loads(archive.read(entry))
    return data if isinstance(data, dict) else {}


def matching_receipts(
    gh: GitHub, root: Path, commit: str
) -> Iterator[tuple[int, str, str, dict[str, Any], dict[str, Any]]]:
    pulls = gh.api("GET", f"commits/{commit}/pulls")
    matching = [
        pr
        for pr in pulls
        if pr.get("merged_at")
        and pr.get("merge_commit_sha") == commit
        and pr["base"]["ref"] == "main"
        and pr["head"]["repo"]
        and pr["head"]["repo"]["full_name"] == gh.repository
    ]
    if len(matching) != 1:
        return
    pr = matching[0]
    head = pr["head"]["sha"]
    if not SHA.fullmatch(head):
        return
    tree = git(root, "rev-parse", f"{commit}^{{tree}}")
    runs = gh.api(
        "GET",
        f"actions/workflows/pr_ci.yml/runs?head_sha={head}&event=pull_request&status=completed&per_page=15",
    )
    for run in runs["workflow_runs"]:
        if run["head_sha"] != head or run["conclusion"] != "success":
            continue
        run_id = int(run["id"])
        try:
            receipt = receipt_from_run(gh, run_id)
        except (
            subprocess.CalledProcessError,
            KeyError,
            ValueError,
            zipfile.BadZipFile,
        ):
            continue
        if receipt.get("schema") == 2:
            # Reruns of failed jobs retain receipts from successful Linux jobs.
            attempt = receipt.get("attempt")
            if type(attempt) is not int or not 1 <= attempt <= run["run_attempt"]:
                continue
        yield int(pr["number"]), tree, head, run, receipt


def attribution(
    gh: GitHub, root: Path, commit: str, test: str
) -> dict[str, Any] | None:
    for pr, tree, head, run, receipt in matching_receipts(gh, root, commit):
        run_id = int(run["id"])
        if verified_omission(receipt, tree, head, test, run_id):
            return {
                "pr": pr,
                "commit": commit,
                "test": test,
                "pr_run": run_id,
                "rule": "symbol-no-matching-edge",
                "rule_reasons": receipt.get("rule_reasons", {}),
            }
    return None


COVERAGE_SCHEMA = 1


def coverage_verdict(receipt: dict[str, Any]) -> str:
    """Verify selector evidence, not merely a successful first-bad replay."""
    selection = receipt.get("selection_receipt")
    test = receipt.get("test")
    if not (
        receipt.get("schema") == COVERAGE_SCHEMA
        and isinstance(test, str)
        and TEST.fullmatch(test)
        and isinstance(receipt.get("case"), str)
        and (receipt["case"] == test or receipt["case"].startswith(test + "::"))
        and receipt.get("reproduced") is True
        and isinstance(receipt.get("signature"), str)
        and receipt["signature"].strip()
        and all(
            isinstance(receipt.get(key), str) and SHA.fullmatch(receipt[key])
            for key in (
                "commit",
                "first_bad_tree",
                "pr_head",
                "baseline",
                "nightly_head",
            )
        )
        and type(receipt.get("pr")) is int
        and receipt["pr"] > 0
        and type(receipt.get("pr_run")) is int
        and receipt["pr_run"] > 0
        and isinstance(selection, dict)
    ):
        return "unresolved"
    if not (
        selection.get("schema") in (1, 2)
        and selection.get("run_id") == receipt["pr_run"]
        and selection.get("pr_head") == receipt["pr_head"]
        and selection.get("tested_git_tree") == receipt["first_bad_tree"]
        and selection.get("run_outcome") == "success"
        and isinstance(selection.get("effective_selected"), list)
        and isinstance(selection.get("gate_mode"), str)
        and selection["gate_mode"]
        and not selection["gate_mode"].startswith("unknown")
        and receipt.get("selector_mode") == selection["gate_mode"]
        and type(receipt.get("included")) is bool
        and receipt["included"] == (test in selection["effective_selected"])
    ):
        return "unresolved"
    if receipt["included"]:
        return "verified-non-escape"
    if verified_omission(
        selection,
        receipt["first_bad_tree"],
        receipt["pr_head"],
        test,
        receipt["pr_run"],
    ):
        return "confirmed-escape"
    return "unresolved"


def negative_coverage(
    gh: GitHub,
    root: Path,
    commit: str,
    test: str,
    case: str,
    signature: str,
    baseline: str,
    head: str,
) -> dict[str, Any]:
    """Record the matching PR selection alongside a reproduced failing case."""
    result: dict[str, Any] = {
        "schema": COVERAGE_SCHEMA,
        "test": test,
        "case": case,
        "signature": signature,
        "baseline": baseline,
        "nightly_head": head,
        "commit": commit,
        "first_bad_tree": git(root, "rev-parse", f"{commit}^{{tree}}"),
        "reproduced": True,
        "status": "unresolved",
        "pr": None,
        "pr_head": None,
        "pr_run": None,
        "selector_mode": None,
        "included": None,
        "selection_receipt": None,
    }
    for pr, tree, pr_head, run, selection in matching_receipts(gh, root, commit):
        candidate = {
            **result,
            "pr": pr,
            "first_bad_tree": tree,
            "pr_head": pr_head,
            "pr_run": int(run["id"]),
            "selection_receipt": selection,
            "selector_mode": selection.get("gate_mode"),
            "included": (
                test in selection["effective_selected"]
                if isinstance(selection.get("effective_selected"), list)
                else None
            ),
        }
        candidate["status"] = coverage_verdict(candidate)
        if candidate["status"] == "confirmed-escape":
            return candidate
        if candidate["status"] == "verified-non-escape":
            result = candidate
    return result


def coverage_files(payload: dict[str, Any]) -> dict[str, str]:
    """All observed cases must have verified inclusion to clear a failing file."""
    coverage = payload.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("schema") != COVERAGE_SCHEMA:
        return {}
    failures, receipts = coverage.get("failures"), coverage.get("receipts")
    if not isinstance(failures, dict) or not isinstance(receipts, list):
        return {}
    result = {}
    for test, cases in failures.items():
        if (
            not isinstance(cases, list)
            or not cases
            or not all(isinstance(c, str) for c in cases)
        ):
            return {}
        verdicts = []
        for case in cases:
            matches = [
                r
                for r in receipts
                if isinstance(r, dict)
                and r.get("test") == test
                and r.get("case") == case
            ]
            verdicts.append(
                coverage_verdict(matches[0]) if len(matches) == 1 else "unresolved"
            )
        result[test] = (
            "confirmed-escape"
            if "confirmed-escape" in verdicts
            else "verified-non-escape"
            if all(v == "verified-non-escape" for v in verdicts)
            else "unresolved"
        )
    return result


def complete_coverage(payload: dict[str, Any], observed: int, misses: set[str]) -> bool:
    files = coverage_files(payload)
    return (
        observed > 0
        and len(files) == observed
        and "unresolved" not in files.values()
        and {test for test, status in files.items() if status == "confirmed-escape"}
        == misses
    )


DEFAULT_ESCAPE_RATE_THRESHOLD = 0.05
# The rate covers one nightly replay; no rolling window is stored across runs.
ESCAPE_RATE_SCOPE = "single-nightly"
# measured: every failing file has verified selector coverage; partial: a lower
# bound because some files remain unresolved; unavailable: attribution did not run.
ATTRIBUTION_STATES = frozenset({"measured", "partial", "unavailable"})


def escape_rate_summary(
    confirmed_misses: int,
    observed_failures: int,
    *,
    threshold: float = DEFAULT_ESCAPE_RATE_THRESHOLD,
    attribution: str = "measured",
    reason: str | None = None,
) -> dict[str, Any]:
    """Compute one nightly's selector escape rate and whether to trip the kill switch.

    Only a measured or partial attribution has a rate. A partial rate is a lower
    bound, so it still trips the kill switch when it exceeds the threshold.
    """
    if confirmed_misses < 0 or observed_failures < 0:
        raise ValueError("counts must be non-negative")
    if confirmed_misses > observed_failures:
        raise ValueError("confirmed_misses cannot exceed observed_failures")
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("threshold must be between 0.0 and 1.0")
    if attribution not in ATTRIBUTION_STATES:
        raise ValueError(f"unknown attribution state: {attribution!r}")
    if attribution == "unavailable" and confirmed_misses:
        raise ValueError("unavailable attribution cannot confirm misses")
    ratio = (
        confirmed_misses / observed_failures
        if attribution != "unavailable" and observed_failures
        else None
    )
    # Compare the exact ratio; only the reported value is rounded.
    trip = ratio is not None and ratio > threshold
    rate = round(ratio, 4) if ratio is not None else None
    return {
        "confirmed_misses": confirmed_misses,
        "observed_failures": observed_failures,
        "escape_rate": rate,
        "threshold": threshold,
        "trip_kill_switch": trip,
        "kill_switch_var": "CI_DISABLE_SYMBOL_SELECTION=true" if trip else None,
        "attribution": attribution,
        "attribution_reason": reason,
        "scope": ESCAPE_RATE_SCOPE,
    }


def emit_escape_rate_summary(
    stats: dict[str, Any], *, summary: Path | None = None
) -> str:
    """Emit this nightly's escape-rate status to stdout and an optional step summary."""
    confirmed = int(stats["confirmed_misses"])
    observed = int(stats["observed_failures"])
    raw_rate = stats["escape_rate"]
    threshold = float(stats["threshold"])
    trip = bool(stats["trip_kill_switch"])
    kill_switch = stats.get("kill_switch_var")
    attribution = stats["attribution"]
    reason = stats.get("attribution_reason")
    if raw_rate is None:
        rate_text = "not measured"
    elif attribution == "partial":
        rate_text = f"at least {float(raw_rate):.2%}"
    else:
        rate_text = f"{float(raw_rate):.2%}"
    prefix = (
        f"Selector escape rate for this nightly only: {confirmed}/{observed} "
        f"({rate_text}, threshold {threshold:.2%})"
    )
    if trip and kill_switch:
        line = (
            f"{prefix} — kill switch triggered: set repository variable {kill_switch}"
        )
        print(line)
        print(f"::warning::{line}")
        status = f"TRIP KILL SWITCH (`{kill_switch}`)"
    elif raw_rate is None:
        if not reason:
            reason = (
                "no observed failing test files"
                if not observed
                else "attribution did not run"
            )
        line = f"{prefix} — unattributed: {reason}"
        print(line)
        status = f"UNATTRIBUTED ({reason})"
    elif attribution == "partial":
        line = f"{prefix} — partial attribution: {reason or 'attribution incomplete'}"
        print(line)
        status = f"PARTIAL ({reason or 'attribution incomplete'})"
    else:
        line = f"{prefix} — within threshold"
        print(line)
        status = "OK"
    if summary is not None:
        summary.parent.mkdir(parents=True, exist_ok=True)
        markdown = (
            "\n### Linux symbol selector escape rate (this nightly only)\n\n"
            "One nightly replay, not a rolling or standing rate.\n\n"
            "| Confirmed misses | Observed failing files | Escape rate | Threshold "
            "| Attribution | Action |\n"
            "| ---: | ---: | ---: | ---: | --- | --- |\n"
            f"| {confirmed} | {observed} | {rate_text} | {threshold:.2%} "
            f"| {attribution} | {status} |\n"
        )
        with summary.open("a", encoding="utf-8") as stream:
            stream.write(markdown)
    return line


def _write_backstop_report(
    output: Path,
    reports: list[dict[str, Any]],
    stats: dict[str, Any],
    coverage: dict[str, Any] | None = None,
) -> None:
    if coverage is not None:
        coverage = {**coverage, "files": coverage_files({"coverage": coverage})}
    output.write_text(
        json.dumps(
            {"schema": 1, "misses": reports, "escape_rate": stats, "coverage": coverage}
        )
        + "\n",
        encoding="utf-8",
    )


def _unattributed(
    output: Path,
    observed_failures: int,
    reason: str,
    *,
    summary: Path | None,
    threshold: float,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stats = escape_rate_summary(
        0,
        observed_failures,
        threshold=threshold,
        attribution="unavailable",
        reason=reason,
    )
    _write_backstop_report(output, [], stats, coverage)
    emit_escape_rate_summary(stats, summary=summary)
    return stats


def investigate(
    gh: GitHub,
    junit: Path,
    run: int,
    output: Path,
    *,
    summary: Path | None = None,
    threshold: float = DEFAULT_ESCAPE_RATE_THRESHOLD,
    real_stand_ins: bool = False,
) -> dict[str, Any]:
    root = Path.cwd().resolve()
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Interim reports stay partial so an interrupted replay is never read as measured.
    incomplete = "attribution did not finish"
    _write_backstop_report(
        output,
        [],
        escape_rate_summary(
            0, 0, threshold=threshold, attribution="partial", reason=incomplete
        ),
    )
    if not junit.is_file():
        print("No regular Linux JUnit; selector attribution unavailable.")
        return _unattributed(
            output, 0, "no regular Linux JUnit", summary=summary, threshold=threshold
        )
    tests = {p.as_posix() for p in test_module_paths(Path())}
    failed = failing_targets(junit, {test for test in tests if TEST.fullmatch(test)})
    observed_failures = len(failed)
    coverage: dict[str, Any] = {
        "schema": COVERAGE_SCHEMA,
        "failures": {test: sorted(nodes) for test, nodes in failed.items()},
        "receipts": [
            {
                "schema": COVERAGE_SCHEMA,
                "test": test,
                "case": node,
                "status": "unresolved",
            }
            for test, nodes in sorted(failed.items())
            for node in sorted(nodes)
        ],
    }
    _write_backstop_report(
        output,
        [],
        escape_rate_summary(
            0,
            observed_failures,
            threshold=threshold,
            attribution="partial",
            reason=incomplete,
        ),
        coverage,
    )
    if not failed:
        print("No identifiable failing test files.")
        return _unattributed(
            output,
            0,
            "no identifiable failing test files",
            summary=summary,
            threshold=threshold,
        )
    head = git(root, "rev-parse", "HEAD")
    baseline = green_nightly(gh, root, run, head)
    if not baseline:
        print("No previous full nightly pass.")
        return _unattributed(
            output,
            observed_failures,
            "no previous full nightly pass",
            summary=summary,
            threshold=threshold,
            coverage=coverage,
        )
    commits = git(
        root, "rev-list", "--reverse", "--first-parent", f"{baseline}..{head}"
    ).splitlines()
    if len(commits) > 100 or sum(map(len, failed.values())) > 20:
        print("Nightly replay exceeds the automatic attribution budget.")
        return _unattributed(
            output,
            observed_failures,
            "replay exceeds the automatic attribution budget",
            summary=summary,
            threshold=threshold,
            coverage=coverage,
        )
    reports: list[dict[str, Any]] = []
    for test, nodes in sorted(failed.items()):
        for node, signature in sorted(nodes.items()):

            def runner(
                sha: str, test: str = test, node: str = node, signature: str = signature
            ) -> str:
                return replay(
                    root, output.parent, sha, test, node, signature, real_stand_ins
                )

            if runner(head) != "fail" or runner(baseline) != "pass":
                print(f"{test}: no reproducible current failure or passing baseline")
                continue
            bad, why = first_bad(commits, runner)
            print(f"{test}: {bad or 'unattributed'} ({why})")
            if not bad:
                continue
            evidence = negative_coverage(
                gh, root, bad, test, node, signature, baseline, head
            )
            coverage["receipts"] = [
                evidence if r["test"] == test and r["case"] == node else r
                for r in coverage["receipts"]
            ]
            miss = None
            if coverage_verdict(evidence) == "confirmed-escape":
                miss = {
                    "pr": evidence["pr"],
                    "commit": bad,
                    "test": test,
                    "pr_run": evidence["pr_run"],
                    "rule": "symbol-no-matching-edge",
                    "rule_reasons": evidence["selection_receipt"].get(
                        "rule_reasons", {}
                    ),
                }
            if miss and not any(
                r["test"] == test and r["commit"] == bad for r in reports
            ):
                reports.append(miss)
                confirmed = len({r["test"] for r in reports})
                stats = escape_rate_summary(
                    confirmed,
                    observed_failures,
                    threshold=threshold,
                    attribution="partial",
                    reason=incomplete,
                )
                _write_backstop_report(output, reports, stats, coverage)
    confirmed = len({r["test"] for r in reports})
    unattributed = sum(
        status == "unresolved"
        for status in coverage_files({"coverage": coverage}).values()
    )
    if unattributed:
        stats = escape_rate_summary(
            confirmed,
            observed_failures,
            threshold=threshold,
            attribution="partial",
            reason=(
                f"{unattributed} of {observed_failures} failing test files "
                "not attributed"
            ),
        )
    else:
        stats = escape_rate_summary(confirmed, observed_failures, threshold=threshold)
    _write_backstop_report(output, reports, stats, coverage)
    emit_escape_rate_summary(stats, summary=summary)
    return stats


def publish(
    gh: GitHub,
    run: int,
    report: Path,
    *,
    summary: Path | None = None,
    threshold: float = DEFAULT_ESCAPE_RATE_THRESHOLD,
) -> dict[str, Any] | None:
    payload = json.loads(report.read_text(encoding="utf-8"))
    raw_escape: Any = None
    if isinstance(payload, list):
        raw_misses = payload
    elif isinstance(payload, dict) and isinstance(payload.get("misses"), list):
        raw_misses = payload["misses"]
        raw_escape = payload.get("escape_rate")
    else:
        raise ValueError("Invalid selector miss report format")

    validated: list[tuple[str, str, int, int]] = []
    for miss in raw_misses:
        if not isinstance(miss, dict):
            raise ValueError("Invalid selector miss receipt")
        test, commit, pr, pr_run = (
            miss["test"],
            miss["commit"],
            miss["pr"],
            miss["pr_run"],
        )
        if not (
            isinstance(test, str)
            and isinstance(commit, str)
            and TEST.fullmatch(test)
            and SHA.fullmatch(commit)
            and all(type(n) is int and n > 0 for n in (pr, pr_run))
        ):
            raise ValueError("Invalid selector miss receipt")
        validated.append((test, commit, pr, pr_run))

    stats: dict[str, Any] | None = None
    if (
        isinstance(raw_escape, dict)
        and type(raw_escape.get("observed_failures")) is int
    ):
        confirmed = len({test for test, _, _, _ in validated})
        # Reports without a known state predate it: their rate is only a lower bound.
        state = raw_escape.get("attribution")
        reason = raw_escape.get("attribution_reason")
        if not isinstance(state, str) or state not in ATTRIBUTION_STATES:
            state, reason = "partial", "report does not record attribution state"
        elif state == "unavailable" and confirmed:
            state = "partial"
        if (
            state == "measured"
            and not (confirmed == raw_escape["observed_failures"] and confirmed > 0)
            and not complete_coverage(
                payload,
                raw_escape["observed_failures"],
                {test for test, _, _, _ in validated},
            )
        ):
            state, reason = "partial", "negative selector coverage not established"
        stats = escape_rate_summary(
            confirmed,
            raw_escape["observed_failures"],
            threshold=threshold,
            attribution=state,
            reason=reason if isinstance(reason, str) else None,
        )
        emit_escape_rate_summary(stats, summary=summary)

    extra = ""
    if stats is not None and stats["trip_kill_switch"]:
        bound = "at least " if stats["attribution"] == "partial" else ""
        extra = (
            "\n\nSelector escape rate for this nightly only (not a rolling rate): "
            f"{stats['confirmed_misses']}/{stats['observed_failures']} "
            f"({bound}{stats['escape_rate']:.2%}, "
            f"threshold {stats['threshold']:.2%}). "
            f"Set repository variable `{stats['kill_switch_var']}` to disable "
            "symbol selection until the missed edges are fixed."
        )

    issues = IssueReports(gh)
    for test, commit, pr, pr_run in validated:
        marker = hashlib.sha256(f"{commit}:{test}".encode()).hexdigest()
        issues.issue(
            f"Linux symbol selector missed {test} in PR #{pr}",
            f"<!-- ci-selector-miss:{marker} -->",
            f"PR [#{pr} (first bad merge)](https://github.com/{gh.repository}/pull/{pr}) "
            f"introduced reproducible failure in `{test}` at `{commit}`.\n\n"
            "Rule: `symbol-no-matching-edge` (the legacy selector included the file, "
            "but the enforced symbol set omitted it on the identical Git tree).\n\n"
            f"[PR selection receipt](https://github.com/{gh.repository}/actions/runs/{pr_run}); "
            f"[daily replay](https://github.com/{gh.repository}/actions/runs/{run}). "
            "Add a selector regression and the missing dependency or contract edge."
            f"{extra}",
        )
    return stats


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run", type=int, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--junit", type=Path)
    parser.add_argument(
        "--real-stand-ins",
        action="store_true",
        help="Replay with the originating run's subprocess caller stand-ins.",
    )
    parser.add_argument("--summary", type=Path)
    parser.add_argument(
        "--escape-rate-threshold",
        type=float,
        default=DEFAULT_ESCAPE_RATE_THRESHOLD,
    )
    args = parser.parse_args(argv)
    summary = args.summary
    if summary is None and (env_summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        summary = Path(env_summary)
    gh = GitHub(args.repository)
    if args.junit is not None:
        investigate(
            gh,
            args.junit,
            args.run,
            args.report,
            summary=summary,
            threshold=args.escape_rate_threshold,
            real_stand_ins=args.real_stand_ins,
        )
    else:
        publish(
            gh,
            args.run,
            args.report,
            summary=summary,
            threshold=args.escape_rate_threshold,
        )


if __name__ == "__main__":
    main()
