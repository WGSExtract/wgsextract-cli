#!/usr/bin/env python3
"""Require a passing non-draft area run, not stale draft checks, before landing."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_certifications import BUILD_CONTEXTS, CONTEXTS  # noqa: E402

# #962: GitHub apps whose check runs (linked as /runs/ID, not /actions/runs/ID)
# may count as passing; CodeQL code scanning reports as GitHub Advanced Security.
APP_CHECK_SLUGS = frozenset({"github-advanced-security"})


def app_check_run_id(link: str, repository: str) -> int | None:
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repository)}/runs/(\d+)",
        link,
        flags=re.IGNORECASE,
    )
    return int(match[1]) if match else None


def app_check_verified(
    link: str,
    *,
    repository: str | None,
    head_sha: str | None,
    check_runs: dict[int, dict[str, Any]],
) -> bool:
    check_id = app_check_run_id(link, repository) if repository else None
    check_run = check_runs.get(check_id) if check_id is not None else None
    return (
        check_run is not None
        and head_sha is not None
        and check_run.get("id") == check_id
        and str(check_run.get("html_url", "")).lower() == link.lower()
        and check_run.get("head_sha") == head_sha
        and check_run.get("status") == "completed"
        and check_run.get("conclusion") in {"success", "skipped", "neutral"}
        and (check_run.get("app") or {}).get("slug") in APP_CHECK_SLUGS
    )


def checks_ready(
    checks: list[dict[str, Any]],
    *,
    run_id: int | None = None,
    runs: list[dict[str, Any]] | None = None,
    check_runs: dict[int, dict[str, Any]] | None = None,
    repository: str | None = None,
) -> bool:
    # Attestations are inputs to the ready run, not independent Actions jobs.
    # A failed/missing attestation falls back to hosted checks in that run.
    checks = [
        check
        for check in checks
        if not (
            not check.get("workflow")
            and not check.get("link")
            and check.get("name") in CONTEXTS | BUILD_CONTEXTS
        )
    ]
    if runs is not None:
        latest: dict[int, dict[str, Any]] = {}
        known = {int(run["id"]): run for run in runs}
        head_sha = known[run_id].get("head_sha") if run_id in known else None
        for metadata in runs:
            workflow = int(metadata["workflow_id"])
            if workflow not in latest or int(metadata["id"]) > int(
                latest[workflow]["id"]
            ):
                latest[workflow] = metadata
        reported_workflows = set()
        filtered = []
        for check in checks:
            if check.get("workflow") != "PR area checks":
                match = re.search(
                    r"/actions/runs/(\d+)(?:/|$)", str(check.get("link", ""))
                )
                if not match:
                    if not app_check_verified(
                        str(check.get("link", "")),
                        repository=repository,
                        head_sha=head_sha,
                        check_runs=check_runs or {},
                    ):
                        return False
                    filtered.append(check)
                    continue
                check_run = int(match[1])
                if check_run not in known:
                    return False
                workflow = int(known[check_run]["workflow_id"])
                reported_workflows.add(workflow)
                if check_run != int(latest[workflow]["id"]):
                    continue
            filtered.append(check)
        # A reported workflow's replacement may not have registered jobs yet.
        # Unrelated workflows on the same SHA do not contribute PR checks.
        if any(
            latest[workflow]["status"] != "completed"
            or latest[workflow]["conclusion"] not in {"success", "skipped", "neutral"}
            for workflow in reported_workflows
        ):
            return False
        checks = filtered
    if (
        run_id is None
        or not checks
        or any(
            check.get("workflow") != "PR area checks"
            and check.get("bucket") not in {"pass", "skipping"}
            for check in checks
        )
    ):
        return False
    for gate in checks:
        if (
            gate.get("name") != "required"
            or gate.get("workflow") != "PR area checks"
            or gate.get("bucket") != "pass"
        ):
            continue
        run, separator, _job = str(gate.get("link", "")).rpartition("/job/")
        if not separator or not run.endswith(f"/actions/runs/{run_id}"):
            continue
        run_checks = [
            check
            for check in checks
            if check.get("workflow") == "PR area checks"
            and str(check.get("link", "")).startswith(f"{run}/job/")
        ]
        if (
            all(check.get("bucket") in {"pass", "skipping"} for check in run_checks)
            and any(
                check.get("name") == "changes" and check.get("bucket") == "pass"
                for check in run_checks
            )
            and all(
                check.get("bucket") == "skipping"
                for check in run_checks
                if check.get("name") == "Draft lint and fast tests"
            )
        ):
            return True
    return False


def latest_ready_run(
    runs: list[dict[str, Any]],
    *,
    head_sha: str,
    ready_since: str,
    pr_number: int,
    head_branch: str | None = None,
    head_repository: str | None = None,
) -> int | None:
    titles = {
        f"PR area checks / {action} / ready"
        for action in ("opened", "synchronize", "reopened", "ready_for_review")
    }
    candidates = [
        run
        for run in runs
        # #867: the API reports the run-name ("PR area checks / ACTION / ready")
        # as `name`, so match the workflow by its file.
        if run.get("path") == ".github/workflows/pr_ci.yml"
        and run["event"] == "pull_request"
        and run["head_sha"] == head_sha
        and run["display_title"] in titles
        and datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        >= datetime.fromisoformat(ready_since.replace("Z", "+00:00"))
        and (
            any(pr["number"] == pr_number for pr in run["pull_requests"])
            or (
                not run["pull_requests"]
                and head_branch is not None
                and head_repository is not None
                and run.get("head_branch") == head_branch
                and run.get("head_repository", {}).get("full_name") == head_repository
            )
        )
    ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda run: int(run["id"]))
    if latest["status"] != "completed" or latest["conclusion"] != "success":
        return None
    return int(latest["id"])


def github_json(*arguments: str) -> Any:
    return json.loads(
        subprocess.check_output(["gh", *arguments], text=True, encoding="utf-8")
    )


def app_check_runs(
    checks: list[dict[str, Any]], repository: str
) -> dict[int, dict[str, Any]]:
    ids = {
        check_id
        for check in checks
        if (check_id := app_check_run_id(str(check.get("link", "")), repository))
        is not None
    }
    return {
        check_id: github_json("api", f"repos/{repository}/check-runs/{check_id}")
        for check_id in sorted(ids)
    }


def current_ready_run(
    pr_number: int, repository: str, *, read_json: Callable[..., Any] | None = None
) -> tuple[int | None, list[dict[str, Any]]]:
    if read_json is None:
        read_json = github_json
    owner, name = repository.split("/")
    query = """
    query($owner:String!, $name:String!, $number:Int!) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          headRefOid headRefName headRepository { nameWithOwner } isDraft createdAt
          timelineItems(last:1, itemTypes:[READY_FOR_REVIEW_EVENT]) {
            nodes { ... on ReadyForReviewEvent { id createdAt } }
          }
        }
      }
    }
    """
    arguments = (
        "api",
        "graphql",
        "-f",
        f"query={query}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"number={pr_number}",
    )
    pr = read_json(*arguments)["data"]["repository"]["pullRequest"]
    if not pr or pr["isDraft"]:
        return None, []
    events = pr["timelineItems"]["nodes"]
    ready_since = events[-1]["createdAt"] if events else pr["createdAt"]
    pages = read_json(
        "api",
        "--paginate",
        "--slurp",
        f"repos/{repository}/actions/runs?head_sha={pr['headRefOid']}&per_page=100",
    )
    runs = [
        run
        for page in pages
        for run in page["workflow_runs"]
        if run["head_sha"] == pr["headRefOid"]
        # This helper validates PRs before enqueueing, not merge-group SHAs.
        and run["event"] != "merge_group"
        and (
            run["event"] != "pull_request"
            or any(item["number"] == pr_number for item in run["pull_requests"])
            # GitHub can omit PR associations even for same-repository PR runs.
            or (
                not run["pull_requests"]
                and run.get("head_branch") == pr["headRefName"]
                and (run.get("head_repository") or {}).get("full_name")
                and (run.get("head_repository") or {}).get("full_name")
                == (pr.get("headRepository") or {}).get("nameWithOwner")
            )
        )
    ]
    run_id = latest_ready_run(
        runs,
        head_sha=pr["headRefOid"],
        ready_since=ready_since,
        pr_number=pr_number,
        head_branch=pr.get("headRefName"),
        head_repository=(pr.get("headRepository") or {}).get("nameWithOwner"),
    )
    if read_json(*arguments)["data"]["repository"]["pullRequest"] != pr:
        return None, []
    return run_id, runs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--repo", help="OWNER/REPO; defaults to the current repository")
    args = parser.parse_args()
    try:
        checks = json.load(sys.stdin)
        if not isinstance(checks, list) or not checks:
            raise ValueError("Check report is empty or invalid.")
        repository = (
            args.repo
            or github_json("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
        )
        run_id, runs = current_ready_run(args.pr, repository)
        check_runs = app_check_runs(checks, repository)
    except (
        subprocess.CalledProcessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        print(f"Cannot establish current ready-run validation: {exc}", file=sys.stderr)
        return 1
    if not checks_ready(
        checks,
        run_id=run_id,
        runs=runs,
        check_runs=check_runs,
        repository=repository,
    ):
        print(
            "Checks are incomplete/failing or lack validation for the latest ready run.",
            file=sys.stderr,
        )
        return 1
    print("Non-draft area validation and all reported checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
