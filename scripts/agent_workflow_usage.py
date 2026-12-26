"""Measure retained Copilot CLI accounting without exporting conversation content."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import NotRequired, TypedDict
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scripts.ci_github import GhApiError, gh_api_bytes, gh_api_object

ROLES = ("all", "root", "subagent")
REPOSITORY = "WGSExtract/wgsextract-cli"
REPOSITORIES = {REPOSITORY.casefold(), "theontho/wgsextract-cli"}


class Accounting(TypedDict):
    calls: int
    missing_aiu: int
    missing_prompt: int
    missing_output: int
    nano_aiu: int
    tokens: int
    prompt_histogram: dict[int | str, int]


class CallCoverage(TypedDict):
    calendar_zone: str
    calls_by_date: dict[str, int]


class Collection(TypedDict):
    start_utc: str
    end_utc_exclusive: str
    session_hashes: list[str]
    roles: dict[str, Accounting]
    call_coverage: NotRequired[CallCoverage]


def _belongs(repo: str | None, cwd: str | None) -> bool:
    if repo:
        return repo.strip().casefold().removesuffix(".git") in REPOSITORIES
    return "wgsextract-cli" in PurePosixPath((cwd or "").replace("\\", "/")).parts


def _accounting() -> Accounting:
    return {
        "calls": 0,
        "missing_aiu": 0,
        "missing_prompt": 0,
        "missing_output": 0,
        "nano_aiu": 0,
        "tokens": 0,
        "prompt_histogram": {},
    }


def _timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(
        value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
    )
    if result.tzinfo is None:
        raise ValueError(f"timestamp must include a UTC offset: {value!r}")
    return result.astimezone(timezone.utc)


def collect(
    store: Path, start: datetime, end: datetime, calendar_zone: str = "UTC"
) -> Collection:
    """Collect a half-open interval of call-level metadata from one read-only store."""
    if end <= start:
        raise ValueError("end must be later than start")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    try:
        zone = timezone.utc if calendar_zone == "UTC" else ZoneInfo(calendar_zone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"time zone data not found for {calendar_zone!r}") from exc
    first_date = start.astimezone(zone).date()
    last_date = (end - timedelta(microseconds=1)).astimezone(zone).date()
    calls_by_date = {
        (first_date + timedelta(days=offset)).isoformat(): 0
        for offset in range((last_date - first_date).days + 1)
    }
    # Use coarse indexed bounds, then compare actual timestamps across precisions.
    first_day = start.date().isoformat()
    after_last_day = (end.date() + timedelta(days=1)).isoformat()
    roles = {role: _accounting() for role in ROLES}
    hashes = set()
    with closing(
        sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        for sid, repo, cwd in db.execute(
            "SELECT id, repository, cwd FROM sessions WHERE created_at < ?",
            (after_last_day,),
        ):
            if not _belongs(repo, cwd):
                continue
            for stamp, initiator, parent, prompt, output, aiu in db.execute(
                """SELECT created_at, initiator, parent_tool_call_id, input_tokens,
                          output_tokens, total_nano_aiu
                   FROM assistant_usage_events
                   WHERE session_id = ? AND created_at >= ? AND created_at < ?""",
                (sid, first_day, after_last_day),
            ):
                at = _timestamp(stamp)
                if not start <= at < end:
                    continue
                calls_by_date[at.astimezone(zone).date().isoformat()] += 1
                hashes.add(hashlib.sha256(sid.encode()).hexdigest()[:20])
                role = "subagent" if initiator == "sub-agent" or parent else "root"
                for group in (roles["all"], roles[role]):
                    group["calls"] += 1
                    group["nano_aiu"] += aiu or 0
                    group["tokens"] += (prompt or 0) + (output or 0)
                    group["missing_aiu"] += aiu is None
                    group["missing_prompt"] += prompt is None
                    group["missing_output"] += output is None
                    if prompt is not None:
                        hist = group["prompt_histogram"]
                        hist[prompt] = hist.get(prompt, 0) + 1
    return {
        "start_utc": start.isoformat(),
        "end_utc_exclusive": end.isoformat(),
        "session_hashes": sorted(hashes),
        "roles": roles,
        "call_coverage": {
            "calendar_zone": calendar_zone,
            "calls_by_date": calls_by_date,
        },
    }


def _quantile(histogram: Counter[int], fraction: float) -> int | None:
    rank = math.ceil(histogram.total() * fraction)
    for size, count in sorted(histogram.items()):
        rank -= count
        if rank <= 0:
            return size
    return None


def repository_merges(start: datetime, end: datetime) -> int:
    if end <= start:
        raise ValueError("end must be later than start")

    def ceil_second(at: datetime) -> datetime:
        return at.replace(microsecond=0) + timedelta(seconds=bool(at.microsecond))

    # GitHub's timestamp range includes both endpoints at whole-second precision.
    first = ceil_second(start.astimezone(timezone.utc))
    last = ceil_second(end.astimezone(timezone.utc)) - timedelta(seconds=1)
    if first > last:
        return 0
    bounds = "..".join(at.isoformat().replace("+00:00", "Z") for at in (first, last))
    query = urlencode(
        {"q": f"repo:{REPOSITORY} is:pr is:merged merged:{bounds}", "per_page": 1}
    )
    response = gh_api_object(gh_api_bytes, f"search/issues?{query}")
    count = response.get("total_count")
    if (
        response.get("incomplete_results") is not False
        or type(count) is not int
        or count < 0
    ):
        raise ValueError(
            "GitHub did not return a complete merge count; retry or pass --merges"
        )
    return count


def summarize(
    hosts: Sequence[Collection], merges: int | None = None
) -> dict[str, object]:
    """Pool identical windows against a shared repository-wide merge denominator."""
    if not hosts or (merges is not None and merges < 0):
        raise ValueError(
            "supply at least one collection and a nonnegative merge override"
        )
    start, end = hosts[0]["start_utc"], hosts[0]["end_utc_exclusive"]
    seen: set[str] = set()
    for host in hosts:
        if (host["start_utc"], host["end_utc_exclusive"]) != (start, end):
            raise ValueError("collections do not cover the same interval")
        if seen.intersection(host["session_hashes"]):
            raise ValueError(
                "overlapping sessions across collections; refusing to double count"
            )
        seen.update(host["session_hashes"])

    if merges is None:
        merges = repository_merges(_timestamp(start), _timestamp(end))

    roles = {}
    for role in ROLES:
        groups = [host["roles"][role] for host in hosts]
        histogram: Counter[int] = Counter()
        for group in groups:
            histogram.update(
                {int(size): count for size, count in group["prompt_histogram"].items()}
            )
        calls = sum(group["calls"] for group in groups)
        aiu = sum(group["nano_aiu"] for group in groups) / 1e9
        tokens = sum(group["tokens"] for group in groups)
        missing_aiu = sum(group["missing_aiu"] for group in groups)
        missing_prompt = sum(group["missing_prompt"] for group in groups)
        missing_output = sum(group["missing_output"] for group in groups)
        roles[role] = {
            "calls": calls,
            "aiu": aiu,
            "tokens": tokens,
            "missing_aiu": missing_aiu,
            "missing_prompt": missing_prompt,
            "missing_output": missing_output,
            "aiu_per_merge": aiu / merges
            if calls and merges and not missing_aiu
            else None,
            "tokens_per_merge": tokens / merges
            if calls and merges and not (missing_prompt or missing_output)
            else None,
            "prompt_p50": _quantile(histogram, 0.5),
            "prompt_p90": _quantile(histogram, 0.9),
        }
    return {
        "start_utc": start,
        "end_utc_exclusive": end,
        "repo_merges": merges,
        "call_coverage_by_collection": [host.get("call_coverage") for host in hosts],
        "roles": roles,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collector = commands.add_parser(
        "collect", help="read one host's retained call metadata"
    )
    collector.add_argument(
        "--store", type=Path, default=Path.home() / ".copilot/session-store.db"
    )
    collector.add_argument(
        "--start", required=True, help="inclusive timestamp with UTC offset"
    )
    collector.add_argument(
        "--end", required=True, help="exclusive timestamp with UTC offset"
    )
    collector.add_argument(
        "--calendar-zone",
        default="UTC",
        help="time zone for daily call counts, e.g. America/Los_Angeles (default: UTC)",
    )
    summary = commands.add_parser(
        "summarize",
        help="pool host metadata and fetch the merge count from GitHub by default",
    )
    summary.add_argument(
        "--merges",
        type=int,
        help="override the all-repository merge count without accessing GitHub",
    )
    summary.add_argument("collections", type=Path, nargs="+")
    args = parser.parse_args(argv)
    try:
        result = (
            collect(
                args.store,
                _timestamp(args.start),
                _timestamp(args.end),
                args.calendar_zone,
            )
            if args.command == "collect"
            else summarize(
                [
                    json.loads(path.read_text(encoding="utf-8"))
                    for path in args.collections
                ],
                args.merges,
            )
        )
    except (OSError, sqlite3.Error, GhApiError, ValueError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
