"""Replay observation-map lane selection on merged PRs at their own trees."""

from __future__ import annotations

import json
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.ci_changes import routes
from scripts.ci_github import gh_api_bytes
from scripts.ci_impact_fetch import _artifact, _download, trusted_runs
from scripts.ci_impact_gate import plan
from scripts.ci_impact_shadow import (
    GateDecision,
    fresh_observations,
    lane_tests,
    observation_map,
    parse_selection,
)
from scripts.ci_moves import select_moves
from scripts.ci_select_replay import failed_test_files
from scripts.ci_select_tests import (
    import_graph,
    os_selection,
    ready_test_selection,
    select_tests,
    selection_context,
)
from scripts.ci_test_dependencies import repository_guard_targets, test_inputs
from scripts.ci_test_tiers import shared_fake_data

# Median minutes per ready run for broad (>300 file) selections, all jobs of
# the lane, after the #1551 cutover (#2292 phase 1, out/2292/report.md).
FULL_LANE_MINUTES = {"ubuntu": 22.5, "macos": 39.4, "windows": 36.8, "arm64": 17.6}
LANES = tuple(FULL_LANE_MINUTES)
LOG_LANES = {"ubuntu /": "ubuntu", "macos /": "macos", "windows /": "windows"}
LOG_LANES["arm64 /"] = "arm64"


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=root, text=True, encoding="utf-8"
    ).strip()


def download_maps(repository: str, directory: Path) -> list[dict[str, Any]]:
    """Keep every unexpired trusted main map with the time it became usable."""
    directory.mkdir(parents=True, exist_ok=True)
    index = directory / "index.json"
    known = json.loads(index.read_text(encoding="utf-8")) if index.is_file() else []
    seen = {
        (entry["run_id"], entry["attempt"])
        for entry in known
        if (directory / entry["file"]).is_file()
    }
    known = [entry for entry in known if (entry["run_id"], entry["attempt"]) in seen]
    for run in trusted_runs(gh_api_bytes, repository, max_age=timedelta(days=7)):
        key = (run["id"], run["run_attempt"])
        if (
            key in seen
            or (artifact := _artifact(gh_api_bytes, repository, run)) is None
        ):
            continue
        data = _download(gh_api_bytes, repository, artifact)
        if data is None:
            continue
        file = directory / f"{key[0]}-{key[1]}.json.gz"
        file.write_bytes(data)
        known.append(
            {
                "run_id": key[0],
                "attempt": key[1],
                "source_sha": run["head_sha"],
                "created_at": artifact["created_at"],
                "available_at": run["updated_at"],
                "file": file.name,
            }
        )
        seen.add(key)
    known.sort(
        key=lambda entry: entry.get("created_at", entry["available_at"]), reverse=True
    )
    index.write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8")
    return known


def usable_map(
    root: Path, maps: list[dict[str, Any]], directory: Path, base: str, now: datetime
) -> Path | None:
    """Mirror the fetcher: the newest published map valid for the tested base."""
    for entry in maps:
        if datetime.fromisoformat(entry["available_at"]) > now:
            continue
        file = directory / str(entry["file"])
        evidence, gap = observation_map(root, file, base)
        if gap is None:
            manifest = evidence["manifest"]
            if all(
                manifest[key] == entry[key]
                for key in ("run_id", "attempt", "source_sha")
            ) and fresh_observations(root, manifest, now):
                return file
    return None


def lane_failures(log: str) -> dict[str, set[str]]:
    """Failed test files by pytest lane; other jobs keep their own selections."""
    result: dict[str, set[str]] = {}
    for line in log.splitlines():
        job = line.split("\t", 1)[0]
        lane = next((v for k, v in LOG_LANES.items() if job.startswith(k)), "other")
        result.setdefault(lane, set()).update(failed_test_files(line))
    return result


def lane_minutes(
    lane: str, selection: list[str] | str, tests: set[str], seconds: dict[str, float]
) -> float:
    """Scale the lane's broad-run cost by Linux per-file test time."""
    default = sum(seconds.values()) / len(seconds) if seconds else 1.0
    total = sum(seconds.get(test, default) for test in tests)
    chosen = tests if selection == "all" else tests & set(selection)
    return (
        FULL_LANE_MINUTES[lane]
        * sum(seconds.get(test, default) for test in chosen)
        / max(total, 1e-9)
    )


def _clear_checkout_caches() -> None:
    for cached in (import_graph, selection_context, test_inputs, shared_fake_data):
        cached.cache_clear()


def replay_record(
    root: Path,
    worktree: Path,
    record: dict[str, Any],
    maps: list[dict[str, Any]],
    directory: Path,
    output: Path,
) -> dict[str, Any]:
    """Score the routed and narrowed lanes on the squash commit and its parent."""
    merge = record["merge_commit"]
    if subprocess.run(
        ["git", "cat-file", "-e", f"{merge}^{{commit}}"], cwd=root, check=False
    ).returncode:
        _git(root, "fetch", "-q", "origin", merge)
    _git(worktree, "checkout", "-q", "--detach", merge)
    _clear_checkout_caches()
    base = _git(root, "rev-parse", f"{merge}^1")
    now = datetime.fromisoformat(record["merged_at"])
    paths = sorted(
        filter(
            None,
            _git(worktree, "diff", "--name-only", "--no-renames", base, merge).split(
                "\n"
            ),
        )
    )
    moves = select_moves(base, merge, repository=worktree)
    selected = (
        select_tests(paths, repository=worktree)
        if moves is None
        else sorted(
            {*moves.tests, *repository_guard_targets(paths, repository=worktree)}
        )
    )
    tests = ready_test_selection(paths, selected, repository=worktree)
    cli = routes(paths, repository=worktree)["cli"]
    legacy = os_selection(paths, tests, cli=cli, repository=worktree)
    observations = usable_map(worktree, maps, directory, base, now)
    decisions: dict[str, GateDecision] = {
        lane: {
            "mode": "routed-platform" if cli else "not-cli",
            "selection": parse_selection(legacy[lane]),
        }
        for lane in LANES
    }
    if cli and legacy["ubuntu"]:
        decisions["ubuntu"] = (
            plan(
                worktree,
                event="pull_request",
                base=base,
                observations=observations,
                legacy=json.dumps(legacy["ubuntu"])
                if legacy["ubuntu"] != "all"
                else "all",
                ready_tier=True,
                disabled=False,
                now=now,
            )
            if observations is not None
            else {
                "mode": "no-usable-map",
                "selection": parse_selection(legacy["ubuntu"]),
            }
        )
    evidence, _ = (
        observation_map(worktree, observations, base) if observations else ({}, None)
    )
    seconds = evidence.get("seconds", {})
    available = lane_tests(worktree, _git(worktree, "rev-parse", "HEAD"))
    failures: dict[str, set[str]] = {}
    for run in record["failed_runs_checked"]:
        log = output / f"pr-{record['pr']}-run-{run}.log"
        if log.is_file():
            for lane, files in lane_failures(log.read_text(encoding="utf-8")).items():
                failures.setdefault(lane, set()).update(files)
    lanes: dict[str, Any] = {}
    for lane in LANES:
        routed, narrowed = legacy[lane], decisions[lane]["selection"]
        routed_set = available if routed == "all" else set(routed)
        narrowed_set = available if narrowed == "all" else set(narrowed)
        failed = failures.get(lane, set())
        lanes[lane] = {
            "mode": decisions[lane]["mode"],
            "routed_files": len(routed_set),
            "narrowed_files": len(narrowed_set),
            "routed_minutes": round(lane_minutes(lane, routed, available, seconds), 2),
            "narrowed_minutes": round(
                lane_minutes(lane, narrowed, available, seconds), 2
            ),
            "failed_test_files": sorted(failed),
            "routed_misses": sorted(failed - routed_set),
            "narrowed_misses": sorted(failed - narrowed_set),
        }
    return {
        "pr": record["pr"],
        "base": base,
        "merge_commit": merge,
        "map": observations.name if observations else None,
        "cli": cli,
        "lanes": lanes,
    }


def summarize_lanes(records: list[dict[str, Any]]) -> dict[str, Any]:
    modes: dict[str, dict[str, int]] = {}
    totals = {lane: {"routed": 0.0, "narrowed": 0.0} for lane in LANES}
    misses = []
    for record in records:
        for lane, result in record["lanes"].items():
            modes.setdefault(lane, {})
            modes[lane][result["mode"]] = modes[lane].get(result["mode"], 0) + 1
            totals[lane]["routed"] += result["routed_minutes"]
            totals[lane]["narrowed"] += result["narrowed_minutes"]
            if result["narrowed_misses"] or result["routed_misses"]:
                misses.append(
                    {
                        "pr": record["pr"],
                        "lane": lane,
                        "routed_misses": result["routed_misses"],
                        "narrowed_misses": result["narrowed_misses"],
                    }
                )
    saved = sum(lane["routed"] - lane["narrowed"] for lane in totals.values())
    return {
        "prs": len(records),
        "modes": modes,
        "lane_minutes": {
            lane: {key: round(value, 1) for key, value in minutes.items()}
            for lane, minutes in totals.items()
        },
        "estimated_runner_minutes_saved": round(saved, 1),
        "estimated_runner_minutes_saved_per_pr": round(saved / max(len(records), 1), 1),
        "prs_with_narrowed_misses": sorted(
            {miss["pr"] for miss in misses if miss["narrowed_misses"]}
        ),
        "prs_with_routed_misses": sorted(
            {miss["pr"] for miss in misses if miss["routed_misses"]}
        ),
        "misses": misses,
        "estimate_method": (
            "Per lane: post-cutover median broad-run minutes scaled by the Linux "
            "map's per-file test seconds of the selection; routed is today's ready "
            "lane input, narrowed the observation-map decision. Not billing."
        ),
    }


def _replay_chunk(
    root: Path,
    index: int,
    records: list[dict[str, Any]],
    maps: list[dict[str, Any]],
    directory: Path,
    output: Path,
) -> list[dict[str, Any]]:
    """One detached worktree per worker keeps per-checkout caches coherent."""
    worktree = output / f"worktree-{index}"
    if not worktree.exists():
        _git(root, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")
    results = []
    os.chdir(worktree)
    try:
        for record in records:
            results.append(
                replay_record(root, worktree, record, maps, directory, output)
            )
            print(f"PR {record['pr']}: lanes replayed", flush=True)
    finally:
        os.chdir(root)
        _git(root, "worktree", "remove", "--force", str(worktree))
    return results


def replay_lanes(
    root: Path,
    records: list[dict[str, Any]],
    maps: list[dict[str, Any]],
    directory: Path,
    output: Path,
    *,
    jobs: int = 1,
) -> dict[str, Any]:
    root, directory, output = root.resolve(), directory.resolve(), output.resolve()
    if any(not record.get("merge_commit") for record in records):
        raise ValueError(
            "Lane replay needs a merge commit for every PR; "
            "regenerate replay.json without --reuse-evidence."
        )
    chunks = [records[index::jobs] for index in range(jobs)]
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        done = pool.map(
            _replay_chunk,
            *zip(
                *(
                    (root, index, chunk, maps, directory, output)
                    for index, chunk in enumerate(chunks)
                ),
                strict=True,
            ),
        )
        by_pr = {result["pr"]: result for chunk in done for result in chunk}
    results = [by_pr[record["pr"]] for record in records]
    (output / "lanes.json").write_text(
        json.dumps(results, indent=2) + "\n", encoding="utf-8"
    )
    summary = summarize_lanes(results)
    (output / "lanes-summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    return summary
