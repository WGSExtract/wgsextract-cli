#!/usr/bin/env python3
"""Budget hosted runners before ready PRs and macOS dispatches (#1373, #1929).

Inspects this repository's pull requests, workflow runs and jobs
through `gh api`. Exit 0 means a PR may be marked ready; exit 3 means hold.
Pass --pr for a priority PR to bypass the gate (hands-off and land-asap
labels do not change capacity admission). Otherwise hold while a priority PR
job or any merge_group job is queued for a runner, more than --max-ready
ready-PR area matrices are in flight, or the PR's macOS fan-out won't fit.
Use --dispatch-macos before triggering a manual macOS workflow or release.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import ci_admission  # noqa: E402
from scripts import ci_capacity_macos as macos  # noqa: E402
from scripts.ci_github import read_many  # noqa: E402

OK = 0
ERROR = 1
HOLD = 3
AREA_WORKFLOW = ".github/workflows/pr_ci.yml"
ACTIVE_RUN_STATUSES = ("queued", "in_progress")
MACOS_SLOTS = 5
PAGE = 100
MAX_PAGES = 20
# A run without jobs this old is a ghost that never started (seen 11 days stuck).
GHOST_AFTER = timedelta(hours=1)


class Api(Protocol):
    def __call__(self, path: str, /, *args: str) -> Any: ...


def gh_api(path: str, *args: str) -> Any:
    return json.loads(
        subprocess.check_output(
            ["gh", "api", path, *args], text=True, encoding="utf-8", timeout=30
        )
    )


def pages(api: Api, path: str, key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        batch = api(f"{path}{separator}per_page={PAGE}&page={page}")[key]
        items.extend(batch)
        if len(batch) < PAGE:
            return items
    raise RuntimeError(f"More than {MAX_PAGES} pages for {path}; refusing to guess")


def priority_pulls(repository: str, api: Api) -> Iterator[dict[str, Any]]:
    owner, name = repository.split("/", 1)
    query = """
      query($owner: String!, $name: String!, $cursor: String) {
        repository(owner: $owner, name: $name) {
          pullRequests(first: 100, states: OPEN, labels: ["priority"], after: $cursor) {
            nodes {
              number headRefName headRefOid
              headRepository { nameWithOwner }
              mergeQueueEntry { id }
            }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    """
    fields = ("-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}")
    cursor: tuple[str, ...] = ()
    for _ in range(MAX_PAGES):
        response = api("graphql", *fields, *cursor)
        pulls = response["data"]["repository"]["pullRequests"]
        yield from pulls["nodes"]
        if not pulls["pageInfo"]["hasNextPage"]:
            return
        cursor = ("-f", f"cursor={pulls['pageInfo']['endCursor']}")
    raise RuntimeError(f"Too many pages of priority PRs for {repository}")


def pull_infos(
    repository: str, numbers: set[int], api: Api
) -> dict[int, dict[str, Any]]:
    """The REST fields a fan-out forecast reads, for many PRs in one query."""
    pulls = read_many(
        lambda query: api("graphql", "-f", f"query={query}"),
        repository,
        "pullRequest",
        numbers,
        "isDraft baseRefName baseRefOid headRefOid",
    )
    return {
        number: {
            "number": number,
            "draft": pull["isDraft"],
            "base": {"ref": pull["baseRefName"], "sha": pull["baseRefOid"]},
            "head": {"sha": pull["headRefOid"]},
        }
        for number, pull in pulls.items()
    }


@dataclass
class MacCapacity:
    slots: int
    dispatch: bool
    candidate: dict[str, int] = field(default_factory=dict)
    in_progress: int = 0
    queued: int = 0
    fan_out_pending: int = 0
    release_pending: bool = False

    @property
    def reason(self) -> str | None:
        demand = sum(self.candidate.values())
        if not (demand or self.dispatch):
            return None
        if self.release_pending:
            return "macOS work reserved for active release preflight"
        used = self.in_progress + self.queued + self.fan_out_pending
        # A PR whose own fan-out exceeds the budget can still start on an
        # empty pool; don't let a large diff wait forever for impossible room.
        if used and (self.dispatch or used + demand > self.slots):
            load = (
                f"macOS runner budget: {self.in_progress} in progress, {self.queued} queued,"
                f" {self.fan_out_pending} pending fan-out ({self.slots} slots)"
            )
            suffix = (
                "dispatch waits for a gap" if self.dispatch else f"PR needs {demand}"
            )
            return f"{load}; {suffix}"
        return None


@dataclass
class Capacity:
    max_ready: int
    merge_group_queued: int = 0
    merge_group_in_progress: int = 0
    waiting_for_runner: dict[str, int] = field(default_factory=dict)
    ready_matrices: list[dict[str, Any]] = field(default_factory=list)
    priority_bypass: int | None = None
    priority_ci: list[int] = field(default_factory=list)
    priority_queued: list[int] = field(default_factory=list)
    priority_waiting: list[int] = field(default_factory=list)
    macos: MacCapacity | None = None

    @property
    def reasons(self) -> list[str]:
        reasons = []
        if self.priority_waiting:
            numbers = ", ".join(f"#{number}" for number in self.priority_waiting)
            reasons.append(f"priority PR(s) {numbers} with jobs waiting for a runner")
        if self.merge_group_queued:
            reasons.append(
                f"{self.merge_group_queued} merge_group job(s) waiting for a runner"
            )
        dispatch = self.macos is not None and self.macos.dispatch
        if not dispatch and len(self.ready_matrices) > self.max_ready:
            reasons.append(
                f"{len(self.ready_matrices)} ready-PR matrices in flight"
                f" (max {self.max_ready})"
            )
        if self.macos and (reason := self.macos.reason):
            reasons.append(reason)
        return reasons

    @property
    def ok(self) -> bool:
        return not self.reasons

    def report(self) -> dict[str, Any]:
        return {"ok": self.ok, "reasons": self.reasons, **asdict(self)}

    def summary(self) -> str:
        if self.priority_bypass is not None:
            return f"OK to mark ready: priority PR #{self.priority_bypass} skips the capacity gate."
        waiting = sum(self.waiting_for_runner.values())
        operation = (
            "dispatch macOS work"
            if self.macos and self.macos.dispatch
            else "mark ready"
        )
        state = f"OK to {operation}" if self.ok else "HOLD: " + "; ".join(self.reasons)
        return (
            f"{state}. merge_group jobs: {self.merge_group_queued} queued,"
            f" {self.merge_group_in_progress} in progress; jobs waiting for a"
            f" runner: {waiting}; ready matrices in flight:"
            f" {len(self.ready_matrices)}/{self.max_ready}."
        )


def is_ready_matrix(run: dict[str, Any]) -> bool:
    return str(run.get("path", "")).split("@")[0] == AREA_WORKFLOW and str(
        run.get("display_title", "")
    ).endswith("/ ready")


def is_ghost(run: dict[str, Any], jobs: list[dict[str, Any]], now: datetime) -> bool:
    created = datetime.fromisoformat(str(run["created_at"]).replace("Z", "+00:00"))
    return not jobs and now - created > GHOST_AFTER


def run_pr_numbers(
    run: dict[str, Any], priority: dict[int, dict[str, Any]]
) -> set[int]:
    numbers = {pr["number"] for pr in run.get("pull_requests") or []}
    if not numbers:
        # GitHub can omit pull_requests for fork runs; match the exact head.
        run_repo = (run.get("head_repository") or {}).get("full_name", "")
        numbers = {
            number
            for number, pr in priority.items()
            if run_repo
            and run_repo.lower()
            == (pr["headRepository"] or {}).get("nameWithOwner", "").lower()
            and run.get("head_sha") == pr["headRefOid"]
            and run.get("head_branch") == pr["headRefName"]
        }
    return numbers


def measure(
    repository: str,
    max_ready: int,
    api: Api = gh_api,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    *,
    pr: int | None = None,
    macos_slots: int = MACOS_SLOTS,
    dispatch_macos: bool = False,
) -> Capacity:
    capacity = Capacity(max_ready=max_ready)
    priority = {}
    for pull in priority_pulls(repository, api):
        number = pull["number"]
        if number == pr:
            capacity.priority_bypass = pr
            return capacity
        priority[number] = pull
    capacity.priority_queued = sorted(
        number
        for number, pull in priority.items()
        if pull["mergeQueueEntry"] is not None
    )
    priority_ci: set[int] = set()
    priority_waiting: set[int] = set()
    checked = now()
    waiting: Counter[str] = Counter()
    pull_cache: dict[int, dict[str, Any]] = {}
    forecast_cache: dict[tuple[str, str, bool], dict[str, int]] = {}

    ready_pulls: set[int] = set()

    def pull_info(number: int) -> dict[str, Any]:
        unread = ready_pulls - pull_cache.keys()
        if number in unread and len(unread) > 1:
            try:
                pull_cache.update(pull_infos(repository, unread, api))
            except (
                subprocess.SubprocessError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                RuntimeError,
            ):
                # One unreadable PR must not hide the others; read them singly.
                ready_pulls.clear()
        if number not in pull_cache:
            pull_cache[number] = api(f"repos/{repository}/pulls/{number}")
        return pull_cache[number]

    def forecast(pull: dict[str, Any], *, check_certificate: bool) -> dict[str, int]:
        key = (pull["base"]["sha"], pull["head"]["sha"], check_certificate)
        if key not in forecast_cache:
            forecast_cache[key] = macos.forecast(
                repository, pull, api, check_certificate=check_certificate
            )
        return forecast_cache[key]

    def area_jobs(run: dict[str, Any]) -> int:
        head = run.get("head_sha")
        try:
            if head:
                # GitHub sometimes omits pull_requests on ready-for-review runs.
                listed = run.get("pull_requests") or []
                pulls = (
                    [pull_info(pull["number"]) for pull in listed]
                    if listed
                    else api(f"repos/{repository}/commits/{head}/pulls?per_page=100")
                )
                for pull in pulls:
                    if pull["head"]["sha"] == head and not pull.get("draft"):
                        # The route job may have already read certificates.
                        # Use observed jobs to release an active reservation.
                        return forecast(pull, check_certificate=False).get(
                            macos.AREA, 0
                        )
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
            pass
        return macos.AREA_SHARDS

    budget = None
    if macos_slots and (pr is not None or dispatch_macos):
        budget = capacity.macos = MacCapacity(macos_slots, dispatch_macos)
        if pr is not None:
            budget.candidate = forecast(pull_info(pr), check_certificate=True)
    runs = {
        run["id"]: run
        for status in ACTIVE_RUN_STATUSES
        for run in pages(
            api, f"repos/{repository}/actions/runs?status={status}", "workflow_runs"
        )
    }
    inventory = (
        macos.workflow_inventory()
        if budget and (budget.dispatch or budget.candidate)
        else None
    )
    extra_runs = (
        pages(api, f"repos/{repository}/actions/runs?status=pending", "workflow_runs")
        if inventory is not None
        else []
    )
    pending = {
        run["id"]: run
        for run in extra_runs
        if inventory is not None
        and macos.may_have_pending_mac(run, inventory)
        and run["id"] not in runs
    }
    ready_pulls.update(
        pull["number"]
        for run in (runs | pending).values()
        if is_ready_matrix(run)
        for pull in run.get("pull_requests") or []
    )
    for run_id, run in sorted((runs | pending).items()):
        jobs = pages(
            api, f"repos/{repository}/actions/runs/{run_id}/jobs?filter=latest", "jobs"
        )
        ghost = run_id not in pending and is_ghost(run, jobs, checked)
        if budget and not ghost:
            mac_jobs = [job for job in jobs if macos.mac_job(job)]
            budget.in_progress += sum(
                job.get("status") == "in_progress" for job in mac_jobs
            )
            budget.queued += sum(
                job.get("status") in macos.MAC_JOB_STATES - {"in_progress"}
                for job in mac_jobs
            )
            if inventory is not None:
                budget.fan_out_pending += macos.pending_jobs(
                    macos.PendingRun(run, jobs, mac_jobs, area_jobs, budget.slots),
                    inventory,
                )
                if macos.release_has_pending_mac(run, jobs):
                    budget.release_pending = True
        if run_id in pending:
            continue
        # Jobs are created once their needs resolve, so "queued" means waiting
        # for a runner. A fresh run may not have listed its jobs yet.
        queued = sum(job.get("status") == "queued" for job in jobs)
        running = sum(job.get("status") == "in_progress" for job in jobs)
        if queued:
            waiting[str(run.get("event"))] += queued
        if run.get("event") == "merge_group":
            capacity.merge_group_queued += queued
            capacity.merge_group_in_progress += running
        if run.get("event") == "pull_request" and not ghost:
            numbers = run_pr_numbers(run, priority)
            priority_numbers = numbers & priority.keys()
            priority_ci.update(priority_numbers)
            if queued:
                priority_waiting.update(priority_numbers)
            if is_ready_matrix(run) and (queued or running or not jobs):
                capacity.ready_matrices.append(
                    {"run": run_id, "prs": sorted(numbers), "url": run.get("html_url")}
                )
    capacity.priority_ci = sorted(priority_ci)
    capacity.priority_waiting = sorted(priority_waiting)
    capacity.waiting_for_runner = dict(sorted(waiting.items()))
    return capacity


def wait(
    check: Callable[[], Capacity],
    *,
    timeout: float,
    interval: float,
    max_interval: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> Capacity:
    """Poll with exponential backoff until capacity frees; poll last at the deadline."""
    deadline = clock() + timeout
    delay = interval
    while True:
        try:
            capacity = check()
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
            pause = min(delay, deadline - clock())
            if pause <= 0:
                raise
            log(f"Capacity check failed, retrying in {pause:.0f}s: {exc}")
        else:
            pause = min(delay, deadline - clock())
            if capacity.ok or pause <= 0:
                return capacity
            log(f"{capacity.summary()} Rechecking in {pause:.0f}s.")
        sleep(pause)
        delay = min(delay * 2, max_interval)


def main(argv: list[str] | None = None, api: Api = gh_api) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="OWNER/REPO; defaults to the current repository")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--pr", type=int, help="PR number; bypass the gate if priority")
    target.add_argument(
        "--dispatch-macos",
        action="store_true",
        help="wait for a gap before dispatching manual macOS work or a release",
    )
    parser.add_argument(
        "--macos-slots",
        type=int,
        default=MACOS_SLOTS,
        help="hosted macOS job budget (default: %(default)s); 0 disables the macOS gate",
    )
    parser.add_argument(
        "--max-ready",
        type=int,
        default=6,
        help="hold while more than this many ready-PR matrices are in flight (default: %(default)s)",
    )
    parser.add_argument("--wait", action="store_true", help="poll until OK or timeout")
    parser.add_argument(
        "--timeout", type=float, default=7200, help="--wait limit in seconds"
    )
    parser.add_argument(
        "--interval", type=float, default=60, help="first --wait poll delay in seconds"
    )
    parser.add_argument(
        "--max-interval", type=float, default=600, help="--wait backoff cap in seconds"
    )
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument(
        "--admission-log",
        type=Path,
        help="--wait JSONL evidence path; overrides config.toml",
    )
    args = parser.parse_args(argv)
    if args.pr is not None and args.pr <= 0:
        parser.error("--pr must be a positive PR number")
    if not all(
        math.isfinite(value)
        for value in (args.timeout, args.interval, args.max_interval)
    ):
        parser.error("Wait timeout and intervals must be finite")
    if args.max_interval <= 0:
        parser.error("--max-interval must be positive")
    if args.max_ready < 0 or args.timeout < 0 or args.interval <= 0:
        parser.error("--max-ready/--timeout must be >= 0 and --interval > 0")
    if args.macos_slots < 0 or (args.dispatch_macos and args.macos_slots == 0):
        parser.error("--macos-slots must be >= 0 and positive with --dispatch-macos")
    deadline = time.monotonic() + args.timeout
    request: ci_admission.Request | None = None
    try:
        if args.wait:
            request = ci_admission.Request(
                ci_admission.log_path(args.admission_log, args.config),
                args.repo,
                args.pr,
                "dispatch-macos" if args.dispatch_macos else "ready",
            )
            request.record("requested")
            print(
                f"Admission request: {request.request_id} ({request.path})",
                file=sys.stderr,
            )
        repository = (
            args.repo
            or json.loads(
                subprocess.check_output(
                    ["gh", "repo", "view", "--json", "nameWithOwner"],
                    timeout=max(0.0, deadline - time.monotonic())
                    if args.wait and args.timeout > 0
                    else 60,
                    text=True,
                    encoding="utf-8",
                )
            )["nameWithOwner"]
        )

        if request is not None:
            request.repository = repository

        def check() -> Capacity:
            if request is not None and args.pr is not None and request.head_sha is None:
                request.head_sha = api(f"repos/{repository}/pulls/{args.pr}")["head"][
                    "sha"
                ]
            return measure(
                repository,
                args.max_ready,
                api,
                pr=args.pr,
                macos_slots=args.macos_slots,
                dispatch_macos=args.dispatch_macos,
            )

        capacity = (
            wait(
                check,
                timeout=max(0.0, deadline - time.monotonic()),
                interval=args.interval,
                max_interval=max(args.interval, args.max_interval),
            )
            if args.wait
            else check()
        )
        if request is not None:
            request.finish("admitted" if capacity.ok else "timeout")
    except KeyboardInterrupt:
        if request is not None:
            request.finish("interrupted")
        return 130
    except (
        subprocess.SubprocessError,
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
    ) as exc:
        if request is not None:
            try:
                request.finish("error")
            except OSError as write_error:
                print(
                    f"Cannot write admission evidence: {write_error}", file=sys.stderr
                )
        print(f"Cannot read Actions capacity: {exc}", file=sys.stderr)
        return ERROR
    print(json.dumps(capacity.report(), indent=2) if args.json else capacity.summary())
    return OK if capacity.ok else HOLD


if __name__ == "__main__":
    sys.exit(main())
