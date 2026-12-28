#!/usr/bin/env python3
"""Local admission evidence and request-window reports (#2848); no GitHub writes."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import tomllib
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_LOG = Path("out/ci-admission.jsonl")


def log_path(override: Path | None, config: Path) -> Path:
    if override is not None:
        return override.expanduser()
    if not config.exists():
        return DEFAULT_LOG
    with config.open("rb") as stream:
        section = tomllib.load(stream).get("ci_admission", {})
    if not isinstance(section, dict):
        raise ValueError(f"{config}: expected [ci_admission]")
    value = section.get("log", str(DEFAULT_LOG))
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{config}: ci_admission.log must be a nonempty path")
    path = Path(value).expanduser()
    return path if path.is_absolute() else config.parent / path


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def append(path: Path, record: dict[str, Any]) -> None:
    """Append one event and sync it before allowing the caller to proceed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.write(fd, payload) != len(payload):
            raise OSError(f"Incomplete admission record written to {path}")
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass
class Request:
    path: Path
    repository: str | None
    pr: int | None
    mode: str
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    requested_at: str = field(default_factory=timestamp)
    started: float = field(default_factory=time.monotonic)
    head_sha: str | None = None

    def record(self, outcome: str, **extra: Any) -> None:
        append(
            self.path,
            {
                "request_id": self.request_id,
                "requested_at": self.requested_at,
                "repository": self.repository,
                "pr": self.pr,
                "mode": self.mode,
                "head_sha": self.head_sha,
                "outcome": outcome,
                **extra,
            },
        )

    def finish(self, outcome: str) -> None:
        self.record(
            outcome,
            **{f"{outcome}_at": timestamp()},
            elapsed_seconds=max(0.0, time.monotonic() - self.started),
        )


def records(path: Path) -> dict[str, dict[str, Any]]:
    requests: dict[str, dict[str, Any]] = {}
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            try:
                event = json.loads(line)
                request_id = event["request_id"]
                requests.setdefault(request_id, {}).update(event)
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{path}:{number}: invalid admission event") from exc
    return requests


def utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("window timestamps must include a timezone")
    return parsed.astimezone(UTC)


def report(path: Path, since: datetime, until: datetime) -> dict[str, Any]:
    if since >= until:
        raise ValueError("--since must be before --until")
    cohort = [
        item
        for item in records(path).values()
        if since <= utc(item["requested_at"]) < until
    ]
    outcomes = Counter(item["outcome"] for item in cohort)
    waits = sorted(
        float(item["elapsed_seconds"])
        for item in cohort
        if item["outcome"] == "admitted"
    )

    def percentile(fraction: float) -> float | None:
        return waits[math.ceil(len(waits) * fraction) - 1] if waits else None

    return {
        "since": since.isoformat(),
        "until": until.isoformat(),
        "requests": len(cohort),
        "admitted": outcomes["admitted"],
        "never_admitted": len(cohort) - outcomes["admitted"],
        "timeouts": outcomes["timeout"],
        "errors": outcomes["error"],
        "interrupted": outcomes["interrupted"],
        "pending": outcomes["requested"],
        "linked_runs": sum("run_id" in item for item in cohort),
        "pre_admission_seconds": {"p50": percentile(0.5), "p90": percentile(0.9)},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--admission-log", type=Path)
    parser.add_argument("--since", help="inclusive UTC/offset ISO timestamp of request")
    parser.add_argument("--until", help="exclusive UTC/offset ISO timestamp of request")
    parser.add_argument(
        "--link-request", help="request token printed by ci_capacity.py"
    )
    parser.add_argument("--run-id", type=int, help="eventual Actions run ID")
    args = parser.parse_args(argv)
    if args.link_request:
        if not args.run_id or args.run_id <= 0 or args.since or args.until:
            parser.error("--link-request needs a positive --run-id, without a window")
    elif not args.since or not args.until or args.run_id is not None:
        parser.error("supply --since and --until, or --link-request and --run-id")
    from wgsextract_cli.core.file_lock import LockTimeoutError

    try:
        path = log_path(args.admission_log, args.config)
        if args.link_request:
            from wgsextract_cli.core.file_lock import exclusive_lock

            with exclusive_lock(path):
                request = records(path).get(args.link_request)
                if request is None or request.get("outcome") != "admitted":
                    raise ValueError("run links require a known, admitted request")
                if "run_id" in request and request["run_id"] != args.run_id:
                    raise ValueError("request is already linked to a different run")
                append(
                    path,
                    {
                        "request_id": args.link_request,
                        "run_id": args.run_id,
                        "linked_at": timestamp(),
                    },
                )
            print(f"Linked admission {args.link_request} to run {args.run_id}")
        else:
            print(json.dumps(report(path, utc(args.since), utc(args.until)), indent=2))
    except (OSError, ValueError, LockTimeoutError) as exc:
        print(f"Cannot read/write admission evidence: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
