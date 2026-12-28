"""Measure the last completed UTC week from GitHub Actions and PR metadata."""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import statistics
import subprocess
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode

from scripts.ci_certifications import CONTEXTS, WRITERS
from scripts.ci_github import TRUSTED, GitHub, gh_api_bytes, read_many
from scripts.ci_impact_backstop import complete_coverage, coverage_verdict

ROOT = Path(__file__).resolve().parents[1]
_REVIEW_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

Row = dict[str, Any]
READY = "ReadyForReviewEvent"
DRAFT = "ConvertToDraftEvent"
REMOVED = "RemovedFromMergeQueueEvent"
FORCED = "HeadRefForcePushedEvent"
# %s is empty for the first page, then `after: "CURSOR"`.
TIMELINE = """
timelineItems(first:100 %s, itemTypes:[
  READY_FOR_REVIEW_EVENT, CONVERT_TO_DRAFT_EVENT,
  REMOVED_FROM_MERGE_QUEUE_EVENT, HEAD_REF_FORCE_PUSHED_EVENT
]) {
  pageInfo { hasNextPage endCursor }
  nodes {
    __typename
    ... on ReadyForReviewEvent { createdAt }
    ... on ConvertToDraftEvent { createdAt }
    ... on RemovedFromMergeQueueEvent { createdAt reason }
    ... on HeadRefForcePushedEvent { createdAt afterCommit { oid } }
  }
}
"""
CHECKS = """
query($ids:[ID!]!) {
  nodes(ids:$ids) { ... on CheckSuite {
    id
    checkRuns(first:100, filterBy:{checkType:ALL}) {
      pageInfo { hasNextPage }
      nodes { name detailsUrl startedAt completedAt conclusion }
    }
  }}
}
"""


class ReportGitHub(GitHub):
    """Retry transient reads without masking terminal API errors."""

    def request(
        self,
        method: str,
        path: str,
        data: Row | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        for delay in (1, 2, 4, 0):
            try:
                return super().request(
                    method,
                    path,
                    data,
                    timeout=min(timeout, 60) if timeout is not None else 60,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                if (
                    self._request_deadline is not None
                    and time.monotonic() >= self._request_deadline
                ):
                    if isinstance(error, subprocess.TimeoutExpired):
                        raise
                    raise subprocess.TimeoutExpired("gh", 0) from error
                detail = (
                    "timed out"
                    if isinstance(error, subprocess.TimeoutExpired)
                    else (error.stderr or "").strip()
                )
                if not delay or not re.search(
                    r"HTTP (429|5\d\d)|connection reset|timed? out|unexpected EOF",
                    detail,
                    re.I,
                ):
                    raise RuntimeError(
                        f"GitHub report read failed for {path}: {detail}"
                    ) from error
                remaining = (
                    float("inf")
                    if self._request_deadline is None
                    else max(0.0, self._request_deadline - time.monotonic())
                )
                time.sleep(min(delay, remaining))
        raise AssertionError("unreachable")


def stamp(value: str) -> datetime:
    return datetime.fromisoformat(
        value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
    )


def when(row: Row, key: str) -> datetime | None:
    return stamp(row[key]) if row.get(key) else None


def branch_key(ref: Row) -> tuple[str, str]:
    return ((ref.get("repo") or {}).get("full_name", ""), ref["ref"])


def run_key(run: Row) -> tuple[str, str]:
    return ((run.get("head_repository") or {}).get("full_name", ""), run["head_branch"])


def compact_run(run: Row) -> Row:
    # Full API results repeat repository metadata for every workflow and PR.
    # Keep only report fields before holding an entire week's runs in memory.
    return {
        **{
            field: run.get(field)
            for field in (
                "id",
                "path",
                "head_sha",
                "created_at",
                "updated_at",
                "run_started_at",
                "event",
                "conclusion",
                "run_attempt",
                "check_suite_node_id",
            )
        },
        "head_branch": run["head_branch"],
        "head_repository": {"full_name": run_key(run)[0]},
        "pull_requests": [{"number": pr["number"]} for pr in run["pull_requests"]],
    }


def ready_periods(pr: Row) -> list[tuple[datetime, bool]]:
    changes = sorted(
        (stamp(event["createdAt"]), event["__typename"] == READY)
        for event in pr["timeline"]
        if event["__typename"] in {READY, DRAFT}
    )
    initial_ready = not changes[0][1] if changes else not pr["draft"]
    return [(stamp(pr["created_at"]), initial_ready), *changes]


def run_stage(run: Row, pr: Row | None) -> str:
    event = run["event"]
    if event == "pull_request":
        if pr is None:
            return "PR (readiness unknown)"
        at = stamp(run["created_at"])
        return "Ready PR" if ready_at(ready_periods(pr), at) else "Draft PR"
    if event == "push":
        return "Main push" if run["head_branch"] == "main" else "Other push"
    return {
        "merge_group": "Merge queue",
        "schedule": "Scheduled",
        "release": "Release / manual",
        "workflow_dispatch": "Release / manual",
    }.get(event, "Repository automation")


def ready_at(periods: list[tuple[datetime, bool]], at: datetime) -> bool:
    return next((ready for date, ready in reversed(periods) if date <= at), False)


def push_evidence(pr: Row, runs: list[Row]) -> list[tuple[datetime, str]]:
    # The PR area workflow runs for every head, including skipped draft runs.
    # Other workflows can be path-filtered and can arrive out of order.
    signals = {
        (stamp(run["created_at"]), run["head_sha"])
        for run in runs
        if run["path"].split("@", 1)[0] == ".github/workflows/pr_ci.yml"
    }
    signals.update(
        (stamp(event["createdAt"]), event["afterCommit"]["oid"])
        for event in pr["timeline"]
        if event["__typename"] == FORCED and event.get("afterCommit")
    )
    changes: list[tuple[datetime, str]] = []
    for at, sha in sorted(signals):
        if not changes or changes[-1][1] != sha:
            changes.append((at, sha))
    return changes


def hosted_jobs(run: Row) -> Iterable[tuple[int, datetime, datetime]]:
    # Failed-jobs-only reruns clone unchanged checks with the original clock
    # times. Preserve distinct jobs within each attempt even if clocks tie.
    seen: Counter[tuple[str, datetime, datetime, int | None]] = Counter()
    in_attempt: Counter[tuple[int, tuple[str, datetime, datetime, int | None]]] = (
        Counter()
    )
    pattern = rf"/actions/runs/{run['id']}/job/\d+$"
    for job in sorted(run["jobs"], key=lambda item: item.get("attempt", 1)):
        if job["conclusion"] == "SKIPPED" or not re.search(
            pattern, job.get("detailsUrl") or ""
        ):
            continue
        start = when(job, "startedAt")
        end = when(job, "completedAt")
        if start is not None and end is not None and end > start:
            attempt = job.get("attempt", 1)
            key = (job["name"], start, end, job.get("runnerId"))
            in_attempt[attempt, key] += 1
            if in_attempt[attempt, key] > seen[key]:
                seen[key] = in_attempt[attempt, key]
                yield attempt, start, end


def overdue_process_rules(ledger_path: Path, as_of: date) -> list[tuple[str, str]]:
    """Return ``(rule, review_date)`` pairs from ``docs/process_rules.md`` past ``as_of``."""
    if not ledger_path.is_file():
        return []
    overdue: list[tuple[str, str]] = []
    for raw_line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 6 or cells[0] == "Rule" or set(cells[0]) <= {"-", ":"}:
            continue
        review_cell = cells[-1]
        if review_cell.lower() == "retired":
            continue
        match = _REVIEW_DATE_RE.search(review_cell)
        if not match:
            continue
        try:
            due = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if due < as_of:
            overdue.append((cells[0], match.group(1)))
    return overdue


_WEEKLY_HEADER = re.compile(
    r"^\(AI\): \*\*Weekly CI efficiency: (\d{4}-\d{2}-\d{2}) to "
    r"(\d{4}-\d{2}-\d{2}) UTC \(end exclusive\)\*\*"
)


def weekly_record_status(comments: list[Row], start: datetime) -> list[str]:
    """Audit published #764 weeks before the week currently being generated."""
    records: dict[date, Row] = {}
    for comment in comments:
        if comment.get("user", {}).get("login") not in TRUSTED:
            continue
        match = _WEEKLY_HEADER.match(comment.get("body", ""))
        if not match:
            continue
        try:
            first, last = map(date.fromisoformat, match.groups())
        except ValueError:
            continue
        if first.weekday() == 0 and last - first == timedelta(days=7):
            records[first] = comment
    lines = [
        "### Weekly record coverage",
        "",
        "Source: published weekly CI efficiency comments on #764, from the first "
        "published week; excludes the week being generated. Local token/AIU files "
        "under `out/efficiency/` are not visible to hosted CI.",
    ]
    if not records:
        lines.append(
            "- Weekly record history unavailable: no recognized published weeks."
        )
    else:
        cursor = min(records)
        missing = []
        while cursor < start.date():
            if cursor not in records:
                missing.append(
                    f"{cursor:%G-W%V} ({cursor} to {cursor + timedelta(days=7)})"
                )
            cursor += timedelta(days=7)
        lines.append(f"- Missing weekly records: {len(missing)}.")
        lines.extend(f"  - {week}" for week in missing)
    token_record = records.get(start.date())
    token_lines = (
        [
            line
            for line in token_record["body"].splitlines()
            if line.startswith("- Token/AIU evidence: https://")
        ]
        if token_record
        else []
    )
    lines.extend(
        token_lines
        or [
            "- Token data missing: supervisor must supply this week's token/AIU and "
            "per-merged-PR figures or a receipt link in a `- Token/AIU evidence: https://…` "
            "line on this week's #764 comment."
        ]
    )
    return lines


def selector_escape_figures(
    observations: list[Row], start: datetime, end: datetime
) -> list[str]:
    """Publish file-night counts without treating replay-only zero as receipt coverage."""
    lines = [
        "### Attributable Linux selector escapes",
        "",
        f"Observation window: {start:%Y-%m-%d} to {end:%Y-%m-%d} UTC (end exclusive), "
        "dated by scheduled Ubuntu run creation. Each row covers one nightly, not a "
        "rolling or standing rate. Numerator: distinct confirmed missed files; "
        "denominator: observed failing files in that nightly's replay report.",
        "",
        "| Nightly receipt | Numerator | Denominator | Attributable rate | Evidence status |",
        "| --- | ---: | ---: | --- | --- |",
    ]
    receipt_links: set[tuple[str, int]] = set()
    for observation in observations:
        run = observation["run"]
        link = (
            f"https://github.com/{observation['repository']}/actions/runs/{run['id']}"
        )
        label = f"[{run['created_at']}]({link})"
        artifact = observation.get("artifact")
        if artifact:
            label += f" ([report artifact]({link}/artifacts/{artifact}))"
        payload = observation.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        stats = payload.get("escape_rate") or {}
        if not isinstance(stats, dict):
            stats = {}
        misses = payload.get("misses")
        observed = stats.get("observed_failures")
        if (
            not isinstance(misses, list)
            or type(observed) is not int
            or observed < 0
            or any(
                not isinstance(miss, dict)
                or not isinstance(miss.get("test"), str)
                or type(miss.get("pr_run")) is not int
                for miss in misses
            )
        ):
            lines.append(
                f"| {label} | unknown | unknown | unavailable | {observation.get('reason', 'invalid or missing report')} |"
            )
            continue
        confirmed = len({miss["test"] for miss in misses})
        state = stats.get("attribution")
        if confirmed > observed or (state == "unavailable" and confirmed):
            lines.append(
                f"| {label} | unknown | unknown | unavailable | inconsistent report |"
            )
            continue
        if not observed or state == "unavailable":
            rate = "unavailable"
            status = (
                "no failing-file denominator"
                if not observed
                else "attribution unavailable"
            )
        elif state == "measured" and complete_coverage(
            payload, observed, {miss["test"] for miss in misses}
        ):
            rate, status = (
                f"{confirmed / observed:.2%}",
                "measured: complete verified selector coverage receipts",
            )
            receipt_links.update(
                (observation["repository"], receipt["pr_run"])
                for receipt in payload["coverage"]["receipts"]
                if isinstance(receipt, dict)
                and coverage_verdict(receipt) != "unresolved"
            )
        elif confirmed == observed:
            rate, status = (
                f"{confirmed / observed:.2%}",
                "measured: all failing files have confirmed miss receipts",
            )
        else:
            rate, status = (
                f"at least {confirmed / observed:.2%}",
                "partial: negative selector coverage not established",
            )
        lines.append(f"| {label} | {confirmed} | {observed} | {rate} | {status} |")
        receipt_links.update(
            (observation["repository"], miss["pr_run"]) for miss in misses
        )
    if not observations:
        lines.append(
            "| No scheduled Ubuntu runs found | unknown | unknown | unavailable | no nightly evidence |"
        )
    lines.extend(
        f"\nSelector coverage [PR selection receipt {pr_run}](https://github.com/{repository}/actions/runs/{pr_run})."
        for repository, pr_run in sorted(receipt_links)
    )
    lines.extend(
        [
            "",
            "A replay-complete report does not establish negative PR selector coverage. "
            "Without complete verified coverage, 0/N is a lower bound, not a measured zero; "
            "0/0 has no rate. A true measured zero needs negative-coverage receipts. Missing artifacts are unavailable, "
            "not zero. No rates are pooled across nights, and the per-nightly kill-switch "
            "calculation is unchanged.",
            "",
            "Historical reconciliation: four advisory omissions in 215 historical "
            "selection receipts ran under the legacy fallback, not enforced symbol "
            "omission. They are **not confirmed escapes** and are excluded from these "
            "numerators and denominators. "
            "[Parent evidence](https://github.com/WGSExtract/wgsextract-cli/issues/2786#issuecomment-7828512241).",
        ]
    )
    return lines


def collect_selector_observations(
    api: GitHub, start: datetime, end: datetime
) -> list[Row]:
    filters = urlencode(
        {
            "event": "schedule",
            "branch": "main",
            "created": f"{start:%Y-%m-%dT%H:%M:%SZ}..{end:%Y-%m-%dT%H:%M:%SZ}",
        }
    )
    runs = api.pages(f"actions/workflows/ubuntu_ci.yml/runs?{filters}", "workflow_runs")
    observations = []
    for run in sorted(runs, key=lambda row: row["created_at"]):
        if not start <= stamp(run["created_at"]) < end:
            continue
        row: Row = {"repository": api.repository, "run": run}
        artifacts = api.pages(
            f"actions/runs/{run['id']}/artifacts?name=linux-selector-misses",
            "artifacts",
        )
        found = [
            artifact
            for artifact in artifacts
            if artifact["name"] == "linux-selector-misses" and not artifact["expired"]
        ]
        row["reason"] = (
            "report artifact missing or expired (successful nightlies do not emit replay reports)"
        )
        if len(found) == 1 and found[0]["size_in_bytes"] <= 2_000_000:
            artifact = found[0]["id"]
            row["artifact"] = artifact
            try:
                binary = gh_api_bytes(
                    f"repos/{api.repository}/actions/artifacts/{artifact}/zip",
                    retry=True,
                )
                with zipfile.ZipFile(io.BytesIO(binary)) as archive:
                    entry = archive.getinfo("report.json")
                    if entry.file_size > 4_000_000:
                        raise ValueError("report exceeds size limit")
                    payload = json.loads(archive.read(entry))
                    if isinstance(payload, list):
                        row["reason"] = (
                            "legacy receipt list has no failing-file denominator"
                        )
                    elif isinstance(payload, dict):
                        row["payload"] = payload
                    else:
                        raise ValueError("report is not an object")
            except (
                subprocess.SubprocessError,
                KeyError,
                ValueError,
                zipfile.BadZipFile,
            ):
                row["reason"] = "report artifact unreadable or invalid"
        observations.append(row)
    return observations


def report(
    prs: list[Row],
    runs: list[Row],
    start: datetime,
    end: datetime,
    *,
    overdue_rules: Sequence[tuple[str, str]] = (),
    coverage: Sequence[str] = (),
    escapes: Sequence[str] = (),
) -> str:
    pr_by_branch: dict[tuple[str, str], list[Row]] = defaultdict(list)
    pr_by_number = {pr["number"]: pr for pr in prs}
    for pr in prs:
        pr_by_branch[branch_key(pr["head"])].append(pr)
    associated: dict[int, Row] = {}
    pr_runs: dict[int, list[Row]] = defaultdict(list)
    for run in runs:
        if run["event"] != "pull_request":
            continue
        at = stamp(run["created_at"])
        candidates = [
            pr_by_number[ref["number"]]
            for ref in run["pull_requests"]
            if ref["number"] in pr_by_number
        ] or pr_by_branch[run_key(run)]
        valid = [
            pr
            for pr in candidates
            if stamp(pr["created_at"]) <= at <= (when(pr, "closed_at") or end)
        ]
        if len(valid) == 1:
            pr = valid[0]
            associated[run["id"]] = pr
            pr_runs[pr["number"]].append(run)

    delays: list[float] = []
    revisions: dict[int, list[tuple[datetime, str]]] = {}
    rework: Counter[str] = Counter()
    for pr in prs:
        number = pr["number"]
        periods = ready_periods(pr)
        first_ready = next((at for at, ready in periods if ready), None)
        merged = when(pr, "merged_at")
        if first_ready is not None and merged is not None and start <= merged < end:
            delays.append((merged - first_ready).total_seconds() / 3600)
        revisions[number] = changes = push_evidence(
            pr, pr_runs[number] + pr.get("prior_runs", [])
        )
        if first_ready is not None:
            rework["pushes"] += sum(
                start <= at < end and first_ready < at for at, _ in changes[1:]
            )
        rework["removals"] += sum(
            event["__typename"] == REMOVED
            and (event["reason"] or "").lower() != "merged"
            and start <= stamp(event["createdAt"]) < end
            for event in pr["timeline"]
        )
        rework["recertifications"] += sum(
            start <= stamp(at) < end for at in pr["recertifications"]
        )

    counts: Counter[str] = Counter()
    rerun_passes: Counter[str] = Counter()
    seconds: Counter[str] = Counter()
    wasted_seconds: Counter[str] = Counter()
    for run in runs:
        linked_pr = associated.get(run["id"])
        stage = run_stage(run, linked_pr)
        cancelled_run = superseded_run = False
        waste: dict[int, bool] = {}
        failed_on_head = rerun_passed = False
        for attempt in run.get("attempts", [run]):
            created = stamp(attempt["created_at"])
            completed = stamp(attempt["updated_at"])
            cancelled = attempt["conclusion"] == "cancelled"
            if (
                run["conclusion"] == "success"
                and attempt.get("head_sha") == run["head_sha"]
            ):
                if attempt["conclusion"] == "failure":
                    failed_on_head = True
                elif (
                    attempt["conclusion"] == "success"
                    and failed_on_head
                    and not rerun_passed
                ):
                    rerun_passed = True
                    if start <= completed < end:
                        rerun_passes[run["path"]] += 1
            superseded = (
                linked_pr is not None
                and attempt["conclusion"] != "skipped"
                and any(
                    created < at < completed and sha != run["head_sha"]
                    for at, sha in revisions[linked_pr["number"]]
                )
            )
            waste[attempt.get("run_attempt", 1)] = cancelled or superseded
            if start <= created < end:
                cancelled_run |= cancelled
                superseded_run |= superseded
        counts["cancelled"] += cancelled_run
        counts["superseded"] += superseded_run
        counts["wasted"] += cancelled_run or superseded_run
        for attempt_number, job_start, job_end in hosted_jobs(run):
            duration = int((min(job_end, end) - max(job_start, start)).total_seconds())
            if duration > 0:
                seconds[stage] += duration
                if waste[attempt_number]:
                    wasted_seconds[stage] += duration

    latency = "no eligible merges"
    if delays:
        p90 = sorted(delays)[math.ceil(len(delays) * 0.9) - 1]
        latency = f"p50 **{statistics.median(delays):.1f} h**, p90 **{p90:.1f} h**"
    return "\n".join(
        [
            f"(AI): **Weekly CI efficiency: {start:%Y-%m-%d} to {end:%Y-%m-%d} UTC (end exclusive)**",
            "",
            f"- First ready → merged: {latency} (n={len(delays)}).",
            f"- Rework: {rework['pushes']} observed pushes after first ready, "
            f"{rework['recertifications']} re-certified heads, {rework['removals']} queue removals.",
            f"- Wasted runs: {counts['wasted']} distinct "
            f"({counts['cancelled']} cancelled, {counts['superseded']} superseded; may overlap).",
            f"- Same-head rerun passes: {rerun_passes.total()} (latest attempt passed).",
            *(
                f"  - `{workflow}`: {count}"
                for workflow, count in rerun_passes.most_common()
            ),
            "",
            "| Stage | Hosted runner-hours | On wasted runs |",
            "| --- | ---: | ---: |",
            *(
                f"| {stage} | {seconds[stage] / 3600:.2f} | {wasted_seconds[stage] / 3600:.2f} |"
                for stage in sorted(seconds)
            ),
            f"| Total | {seconds.total() / 3600:.2f} | {wasted_seconds.total() / 3600:.2f} |",
            *(
                [
                    "",
                    f"- Overdue process-rule reviews ({len(overdue_rules)} as of {end:%Y-%m-%d}):",
                    *(f"  - `{due}`: {rule}" for rule, due in overdue_rules),
                ]
                if overdue_rules
                else []
            ),
            "",
            *coverage,
            "",
            *escapes,
            "",
            "Merged PRs are sampled by merge date; rework is sampled by event date on PRs into `main`. "
            "Head changes are inferred from PR area runs and force-push events. A re-certification "
            "is the first successful `local-ci/` status on a different head after an earlier head "
            "was certified. Superseded means a newer head appeared before the run ended, not "
            "necessarily that GitHub cancelled it. Wasted hours count time on those runs, "
            "including work before cancellation. Runner-hours use completed job timestamps "
            "from repository workflows (all use hosted runners) and exclude queue waits. "
            "Same-head rerun passes count runs whose latest attempt is green; they are dated by "
            "the first successful attempt after a failure, whether or not a PR was merged. "
            "Older runs are included when found in PR area history or when a successful rerun "
            "is found in the 30-day rerun window.",
        ]
    )


def graphql(api: GitHub, query: str, **variables: Any) -> Row:
    response = api.request("POST", "graphql", {"query": query, "variables": variables})
    if response.get("errors"):
        raise RuntimeError(
            f"GitHub could not read report metadata: {response['errors']}"
        )
    return cast(Row, response["data"])


def timelines(api: GitHub, numbers: Iterable[int]) -> dict[int, list[Row]]:
    """Read each PR's review and queue events, many PRs per query."""

    def page(wanted: Iterable[int], after: str = "") -> dict[int, Row]:
        return read_many(
            lambda query: api.request("POST", "graphql", {"query": query}),
            api.repository,
            "pullRequest",
            wanted,
            TIMELINE % after,
        )

    result: dict[int, list[Row]] = {}
    for number, pull in page(numbers).items():
        items = pull["timelineItems"]
        result[number] = list(items["nodes"])
        while items["pageInfo"]["hasNextPage"]:
            cursor = json.dumps(items["pageInfo"]["endCursor"])
            items = page([number], f"after:{cursor}")[number]["timelineItems"]
            result[number].extend(items["nodes"])
    return result


def certifications(
    api: GitHub, heads: set[str], permissions: dict[str, str], end: datetime
) -> list[str]:
    first_success = []
    for sha in sorted(heads):
        statuses = api.pages(f"commits/{sha}/statuses")
        certified = []
        for status in statuses:
            creator = (status.get("creator") or {}).get("login")
            if (
                not creator
                or status["state"] != "success"
                or status["context"] not in CONTEXTS
                or stamp(status["created_at"]) >= end
            ):
                continue
            if creator not in permissions:
                result = api.api("GET", f"collaborators/{creator}/permission")
                permissions[creator] = result["permission"]
            if permissions[creator] in WRITERS:
                certified.append(status["created_at"])
        if certified:
            first_success.append(min(certified))
    return sorted(first_success)[1:]


def prior_area_runs(api: GitHub, pr: Row, lower: datetime) -> list[Row]:
    opened = stamp(pr["created_at"])
    if opened >= lower:
        return []
    key = branch_key(pr["head"])
    filters = urlencode(
        {
            "event": "pull_request",
            "branch": key[1],
            "created": f"{opened:%Y-%m-%dT%H:%M:%SZ}..{lower:%Y-%m-%dT%H:%M:%SZ}",
        }
    )
    return [
        compact_run(run)
        for run in api.pages(
            f"actions/workflows/pr_ci.yml/runs?{filters}", "workflow_runs"
        )
        if run_key(run) == key and stamp(run["created_at"]) < lower
    ]


def rest_jobs(api: GitHub, run: Row) -> list[Row]:
    path = f"actions/runs/{run['id']}"
    return [
        {
            "name": job["name"],
            "detailsUrl": job["html_url"],
            "startedAt": job["started_at"],
            "completedAt": job["completed_at"],
            "conclusion": job["conclusion"].upper() if job["conclusion"] else None,
            "attempt": job["run_attempt"],
            "runnerId": job.get("runner_id"),
        }
        for job in api.pages(f"{path}/jobs?filter=all", "jobs")
        if job["runner_group_name"] == "GitHub Actions"
    ]


def rerun_jobs(api: GitHub, run: Row) -> None:
    path = f"actions/runs/{run['id']}"
    attempts = [
        api.api("GET", f"{path}/attempts/{attempt}")
        for attempt in range(1, run["run_attempt"])
    ] + [run]
    run["attempts"] = [
        dict(attempt, created_at=attempt.get("run_started_at") or attempt["updated_at"])
        if attempt["run_attempt"] > 1
        else dict(attempt)
        for attempt in attempts
    ]
    run["jobs"] = rest_jobs(api, run)


def collect(api: GitHub, start: datetime, end: datetime) -> tuple[list[Row], list[Row]]:
    # Workflows starting the previous day may have jobs finishing in the week.
    lower = start - timedelta(days=1)
    days = [lower + timedelta(days=day) for day in range((end - lower).days)]

    def day_runs(day: datetime) -> list[Row]:
        return [
            compact_run(run)
            for run in api.runs_between(day, day + timedelta(days=1))
            if lower <= stamp(run["created_at"]) < end
            and run["path"].startswith(".github/workflows/")
        ]

    with ThreadPoolExecutor(max_workers=4) as pool:
        runs_by_id = {
            run["id"]: run for batch in pool.map(day_runs, days) for run in batch
        }
        # A run can be retried for 30 days. An older creation date must not
        # hide a rerun that turned green during this report week.
        history = start - timedelta(days=30)

        def delayed_reruns(day: datetime) -> list[Row]:
            return [
                compact_run(run)
                for run in api.runs_between(
                    day, day + timedelta(days=1), status="success"
                )
                if stamp(run["created_at"]) < lower
                and run["run_attempt"] > 1
                and stamp(run["updated_at"]) >= start
                and run["path"].startswith(".github/workflows/")
            ]

        older_days = [
            history + timedelta(days=i) for i in range((lower - history).days)
        ]
        for batch in pool.map(delayed_reruns, older_days):
            runs_by_id.update((run["id"], run) for run in batch)
    heads: dict[tuple[str, str], set[str]] = defaultdict(set)
    for run in runs_by_id.values():
        if run["event"] == "pull_request":
            heads[run_key(run)].add(run["head_sha"])

    candidates: list[Row] = []
    for page in range(1, 101):
        batch = api.api(
            "GET",
            f"pulls?state=all&base=main&sort=updated&direction=desc&per_page=100&page={page}",
        )
        for pr in batch:
            if stamp(pr["updated_at"]) < lower:
                continue
            closed = when(pr, "closed_at")
            if stamp(pr["created_at"]) >= end or (
                closed is not None and closed < lower
            ):
                continue
            candidates.append(pr)
        if len(batch) < 100 or stamp(batch[-1]["updated_at"]) < lower:
            break
    else:
        raise RuntimeError(
            "PR pagination limit exceeded; refusing an incomplete report"
        )

    permissions: dict[str, str] = {}
    events = timelines(api, (pr["number"] for pr in candidates))

    def enrich_pr(pr: Row) -> Row:
        key = branch_key(pr["head"])
        pr["timeline"] = events[pr["number"]]
        previous = prior_area_runs(api, pr, lower)
        pr["prior_runs"] = previous
        pr["recertifications"] = (
            certifications(
                api,
                heads.get(key, set())
                | {run["head_sha"] for run in previous}
                | {pr["head"]["sha"]},
                permissions,
                end,
            )
            if key[0] == api.repository
            else []
        )
        return pr

    with ThreadPoolExecutor(max_workers=4) as pool:
        prs = list(pool.map(enrich_pr, candidates))
        for pr in prs:
            for run in pr["prior_runs"]:
                if run["run_attempt"] > 1 and stamp(run["updated_at"]) >= start:
                    runs_by_id[run["id"]] = run

    runs = list(runs_by_id.values())
    suites: dict[str, list[Row]] = defaultdict(list)
    reruns = []
    for run in runs:
        run["jobs"] = []
        if run["run_attempt"] > 1:
            reruns.append(run)
        elif run["conclusion"] != "skipped":
            suites[run["check_suite_node_id"]].append(run)

    def read_rerun(run: Row) -> None:
        rerun_jobs(api, run)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(read_rerun, reruns))
    suite_ids = list(suites)
    for offset in range(0, len(suite_ids), 30):
        response = graphql(api, CHECKS, ids=suite_ids[offset : offset + 30])
        for suite_id, suite in zip(
            suite_ids[offset : offset + 30], response["nodes"], strict=True
        ):
            checks = suite["checkRuns"] if suite else None
            for run in suites[suite_id]:
                # Large suites and inaccessible GraphQL nodes use paginated
                # Actions jobs, without truncating the runner-hour totals.
                run["jobs"] = (
                    checks["nodes"]
                    if checks and not checks["pageInfo"]["hasNextPage"]
                    else rest_jobs(api, run)
                )
    return prs, runs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True, help="GitHub owner/repository")
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        help="UTC date used to choose the last completed week",
    )
    args = parser.parse_args()
    midnight = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if args.as_of:
        midnight = datetime.combine(args.as_of, datetime.min.time(), midnight.tzinfo)
    end = midnight - timedelta(days=midnight.weekday())
    start = end - timedelta(days=7)
    api = ReportGitHub(args.repository)
    prs, runs = collect(api, start, end)
    comments = api.pages("issues/764/comments")
    observations = collect_selector_observations(api, start, end)
    overdue = overdue_process_rules(ROOT / "docs" / "process_rules.md", end.date())
    print(
        report(
            prs,
            runs,
            start,
            end,
            overdue_rules=overdue,
            coverage=weekly_record_status(comments, start),
            escapes=selector_escape_figures(observations, start, end),
        )
    )


if __name__ == "__main__":
    main()
