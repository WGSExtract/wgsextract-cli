"""GitHub CLI helpers for CI scripts (stdlib + installed gh only)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlencode

TRUSTED = {"github-actions[bot]", "theontho"}
ArtifactApi = Callable[[str], bytes]
TRANSIENT_READ = re.compile(
    r"\bHTTP (?:408|429|5\d\d)\b|rate limit exceeded|"
    r"connection (?:reset|refused)|timed? out|timeout|unexpected EOF|"
    r"temporary failure in name resolution",
    re.I,
)


class GhApiError(subprocess.SubprocessError):
    """A gh API read failed before returning a response."""


def gh_api_bytes(
    path: str,
    *,
    timeout: float = 120,
    retry: bool = False,
    deadline: float | None = None,
) -> bytes:
    """Fetch a binary API response, optionally retrying transient failures."""
    for delay in (1, 2, 0) if retry else (0,):
        remaining = deadline - monotonic() if deadline is not None else timeout
        if remaining <= 0:
            raise GhApiError(
                f"gh api {path} skipped: artifact download deadline reached"
            )
        attempt_timeout = min(timeout, remaining)
        try:
            return subprocess.run(
                ["gh", "api", path],
                check=True,
                capture_output=True,
                timeout=attempt_timeout,
            ).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            detail = (error.stderr or b"").decode("utf-8", errors="replace").strip()
            timed_out = isinstance(error, subprocess.TimeoutExpired)
            if (
                not delay
                or not (timed_out or TRANSIENT_READ.search(detail))
                or (deadline is not None and monotonic() + delay >= deadline)
            ):
                # Transport diagnostics can contain signed artifact redirect URLs.
                detail = re.sub(
                    r"(https?://[^\s\"'?]+)\?[^\s\"']+", r"\1?[redacted]", detail
                )
                status = (
                    f"timed out after {attempt_timeout:g}s"
                    if isinstance(error, subprocess.TimeoutExpired)
                    else f"exit {error.returncode}"
                )
                raise GhApiError(
                    f"gh api {path} failed ({status})"
                    + (f": {detail}" if detail else "")
                ) from None
            sleep(delay)
    raise AssertionError("unreachable")


def gh_api_object(api: ArtifactApi, path: str) -> dict[str, Any]:
    data = json.loads(api(path))
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected response from {path}")
    return data


def gh_json(*args: str) -> Any:
    return json.loads(
        subprocess.check_output(["gh", *args], text=True, encoding="utf-8")
    )


def read_many(
    read: Callable[[str], Any],
    repository: str,
    field: str,
    numbers: Iterable[int],
    selection: str,
    *,
    size: int = 25,
) -> dict[int, dict[str, Any]]:
    """Read many PRs or issues with one GraphQL query per `size` numbers.

    `read` sends a query and returns the whole response; `field` is
    `pullRequest`, `issue` or `issueOrPullRequest`. A number GitHub cannot
    read raises instead of being left out.
    """
    owner, name = (json.dumps(part) for part in repository.split("/"))
    wanted = sorted(set(numbers))
    found: dict[int, dict[str, Any]] = {}
    for offset in range(0, len(wanted), size):
        batch = wanted[offset : offset + size]
        nodes = " ".join(
            f"n{number}: {field}(number: {number}) {{ {selection} }}"
            for number in batch
        )
        response = read(
            f"query {{ repository(owner: {owner}, name: {name}) {{ {nodes} }} }}"
        )
        if response.get("errors"):
            raise RuntimeError(f"GitHub GraphQL errors: {response['errors']}")
        repo = response["data"]["repository"] or {}
        for number in batch:
            if not repo.get(f"n{number}"):
                raise RuntimeError(f"GitHub did not return {field} #{number}")
            found[number] = repo[f"n{number}"]
    return found


@dataclass(frozen=True)
class Evidence:
    failures: str = ""
    log: str = ""


class GitHub:
    def __init__(self, repository: str) -> None:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
            raise ValueError("Expected owner/repository")
        self.repository = repository
        self._evidence: dict[int, Evidence] = {}
        self._request_deadline: float | None = None

    @contextmanager
    def request_deadline(self, deadline: float | None) -> Iterator[None]:
        previous = self._request_deadline
        self._request_deadline = deadline
        try:
            yield
        finally:
            self._request_deadline = previous

    def request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        command = ["gh", "api", "--method", method, path]
        if data is not None:
            command += ["--input", "-"]
        if self._request_deadline is not None:
            remaining = self._request_deadline - monotonic()
            timeout = remaining if timeout is None else min(timeout, remaining)
            if timeout <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
        result = subprocess.run(
            command,
            input=json.dumps(data) if data is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=timeout,
        )
        return json.loads(result.stdout) if result.stdout.strip() else None

    def api(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        return self.request(method, f"repos/{self.repository}/{path}", data)

    def pages(
        self, path: str, key: str | None = None, *, max_pages: int = 100
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            separator = "&" if "?" in path else "?"
            response = self.api("GET", f"{path}{separator}per_page=100&page={page}")
            batch = response[key] if key else response
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise RuntimeError("Pagination limit exceeded; refusing an incomplete decision")

    def evidence(self, job: dict[str, Any]) -> Evidence:
        if job.get("conclusion") == "cancelled" and not job.get("steps"):
            return Evidence()
        job_id = int(job["id"])
        if job_id not in self._evidence:
            self._evidence[job_id] = self.fetch_evidence(job)
        return self._evidence[job_id]

    def fetch_evidence(self, job: dict[str, Any]) -> Evidence:
        """Only failed jobs need logs; gh handles signed redirects without token leaks."""
        check_url = job.get("check_run_url") or ""
        check_id = check_url.rsplit("/", 1)[-1]
        annotations = (
            self.pages(f"check-runs/{int(check_id)}/annotations")
            if check_id.isdecimal()
            else []
        )
        text = "\n".join(
            str(item.get("message", ""))
            for item in annotations
            if item.get("annotation_level") == "failure"
        )
        if re.search(
            r"lost communication|shutdown signal|Upstream package mirror unreachable",
            text,
            re.I,
        ) or not job.get("steps"):
            return Evidence(failures=text)
        return Evidence(failures=text, log=self.log(int(job["id"])))

    def log(self, job_id: int) -> str:
        try:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{self.repository}/actions/jobs/{job_id}/logs",
                    "--allow-escape-sequences",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            return ""
        # Expired/unavailable logs must never make an unknown failure retryable.
        return (
            re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
            if result.returncode == 0
            else ""
        )

    def runs_between(
        self, start: datetime, end: datetime, *, workflow: str = "", status: str = ""
    ) -> list[dict[str, Any]]:
        """Date-filtered run searches cap at 1,000; split before paginating."""
        interval = f"{start:%Y-%m-%dT%H:%M:%SZ}..{end:%Y-%m-%dT%H:%M:%SZ}"
        endpoint = f"actions/workflows/{workflow}/runs" if workflow else "actions/runs"
        filters = {"created": interval}
        if status:
            filters["status"] = status
        path = f"{endpoint}?{urlencode(filters)}&per_page=100"
        first = self.api("GET", path + "&page=1")
        if first["total_count"] >= 1000:
            if (end - start).total_seconds() <= 1:
                raise RuntimeError("Run search remains capped at one-second resolution")
            middle = start + (end - start) / 2
            return self.runs_between(
                start, middle, workflow=workflow, status=status
            ) + self.runs_between(middle, end, workflow=workflow, status=status)
        runs: list[dict[str, Any]] = first["workflow_runs"]
        for page in range(2, (first["total_count"] + 99) // 100 + 1):
            runs.extend(self.api("GET", path + f"&page={page}")["workflow_runs"])
        if len(runs) != first["total_count"]:
            raise RuntimeError(
                "Run search changed during pagination; refusing incomplete rates"
            )
        return runs
