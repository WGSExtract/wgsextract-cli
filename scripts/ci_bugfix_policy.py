"""PR-body, label and GitHub API policy logic for the bugfix red->green check."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import sleep
from typing import Any, Literal

BUG_LABEL = "bug"
EXEMPT_LABEL = "no-regression-test"
MIN_REASON_LENGTH = 5
PLACEHOLDER_REASONS = frozenset({"tbd", "todo", "none", "n/a", "na", "wip"})

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
INLINE_CODE_RE = re.compile(r"(`+)(?!`)(?:(?!\1)[^\n])*?\1")
CLOSING_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"
    r"(?:[ \t]+|:[ \t]*)"
    r"(?:"
    r"#(?P<local>[1-9][0-9]*)"
    r"|(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<repo_num>[1-9][0-9]*)"
    r"|https?://github\.com/(?P<url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(?P<url_num>[1-9][0-9]*)"
    r")\b",
    re.IGNORECASE,
)
REASON_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?no-regression-test(?:\*\*)?[ \t]*:[ \t]*(.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# A deleted issue answers 410 Gone; treat it like a missing one.
MISSING_API_RE = re.compile(r"\bHTTP (?:404|410)\b")
TRANSIENT_API_RE = re.compile(
    r"\bHTTP (?:408|429|5\d\d)\b|rate limit exceeded|"
    r"connection (?:reset|refused)|timed? out|timeout|unexpected EOF|"
    r"temporary failure in name resolution",
    re.IGNORECASE,
)

PolicyStatus = Literal[
    "skip-draft",
    "not-applicable",
    "exempt",
    "error-missing-reason",
    "run",
]


@dataclass(frozen=True)
class PolicyDecision:
    status: PolicyStatus
    bug_issues: tuple[int, ...] = ()
    reason: str | None = None
    error: str | None = None

    @property
    def required(self) -> bool:
        return self.status in {"run", "error-missing-reason"}

    @property
    def should_run_tests(self) -> bool:
        return self.status == "run"


def _strip_fenced_blocks(text: str) -> str:
    output: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if not fence_char:
            if indent <= 3 and (
                stripped.startswith("```") or stripped.startswith("~~~")
            ):
                char = stripped[0]
                count = len(stripped) - len(stripped.lstrip(char))
                if count >= 3:
                    fence_char = char
                    fence_len = count
                    output.append("")
                    continue
            output.append(line)
        else:
            if (
                indent <= 3
                and stripped.startswith(fence_char * fence_len)
                and not stripped.lstrip(fence_char).strip()
            ):
                fence_char = ""
                fence_len = 0
            output.append("")
    return "\n".join(output)


def strip_markdown(text: str, *, strip_inline_code: bool) -> str:
    cleaned = HTML_COMMENT_RE.sub("", text)
    cleaned = _strip_fenced_blocks(cleaned)
    if strip_inline_code:
        cleaned = INLINE_CODE_RE.sub(" ", cleaned)
    return cleaned


def parse_closing_issues(body: str, repository: str) -> list[int]:
    """Return sorted issue numbers closed by the PR body in this repository."""
    if not body:
        return []
    cleaned = strip_markdown(body, strip_inline_code=True)
    target_repo = repository.casefold()
    found: set[int] = set()
    for match in CLOSING_REF_RE.finditer(cleaned):
        if match.group("local"):
            found.add(int(match.group("local")))
        elif match.group("repo") and match.group("repo").casefold() == target_repo:
            found.add(int(match.group("repo_num")))
        elif (
            match.group("url_repo")
            and match.group("url_repo").casefold() == target_repo
        ):
            found.add(int(match.group("url_num")))
    return sorted(found)


def parse_no_regression_reason(body: str) -> str | None:
    """Return the first valid `No-regression-test: <reason>` line from the PR body."""
    if not body:
        return None
    cleaned = strip_markdown(body, strip_inline_code=False)
    for match in REASON_LINE_RE.finditer(cleaned):
        candidate = match.group(1).strip().strip("*_").strip()
        if (
            len(candidate) >= MIN_REASON_LENGTH
            and any(ch.isalnum() for ch in candidate)
            and candidate.casefold() not in PLACEHOLDER_REASONS
        ):
            return candidate
    return None


def _issue_label_names(labels: object) -> list[str]:
    if not isinstance(labels, list):
        return []
    names: list[str] = []
    for item in labels:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
        elif isinstance(item, str):
            names.append(item)
    return names


def issues_phrase(bug_issues: Sequence[int]) -> str:
    if not bug_issues:
        return "a bug issue"
    return "bug issue(s) " + ", ".join(f"#{n}" for n in sorted(set(bug_issues)))


def find_bug_issues(
    issue_numbers: Sequence[int],
    fetch_issue: Callable[[int], dict[str, Any] | None],
) -> tuple[int, ...]:
    """Return the subset of referenced issue numbers carrying the `bug` label."""
    bugs: list[int] = []
    for number in sorted(set(issue_numbers)):
        issue = fetch_issue(number)
        if issue is None:
            print(
                f"Warning: referenced issue #{number} not found; ignoring.",
                file=sys.stderr,
            )
            continue
        if "pull_request" in issue:
            continue
        labels = _issue_label_names(issue.get("labels"))
        if any(label.casefold() == BUG_LABEL for label in labels):
            bugs.append(number)
    return tuple(bugs)


def evaluate_policy(
    *,
    is_draft: bool,
    pr_body: str,
    pr_labels: Sequence[str],
    bug_issues: Sequence[int],
) -> PolicyDecision:
    """Decide whether bugfix red->green verification applies to this PR."""
    bugs = tuple(sorted(set(bug_issues)))
    if is_draft:
        return PolicyDecision(status="skip-draft", bug_issues=bugs)
    if not bugs:
        return PolicyDecision(status="not-applicable")
    has_exempt_label = any(label.casefold() == EXEMPT_LABEL for label in pr_labels)
    if has_exempt_label:
        reason = parse_no_regression_reason(pr_body)
        if reason is not None:
            return PolicyDecision(status="exempt", bug_issues=bugs, reason=reason)
        return PolicyDecision(
            status="error-missing-reason",
            bug_issues=bugs,
            error=(
                f"PR closes {issues_phrase(bugs)} and has the "
                f"'{EXEMPT_LABEL}' label, but the PR body is missing a valid "
                "'No-regression-test: <reason>' line explaining why no "
                "regression test is possible."
            ),
        )
    return PolicyDecision(status="run", bug_issues=bugs)


def gh_api_json(
    path: str,
    *,
    allow_missing: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any] | None:
    """Read a JSON object from the GitHub REST API with bounded transient retries."""
    for delay in (1, 2, 0):
        try:
            result = subprocess.run(
                ["gh", "api", path],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
            )
            data: object = json.loads(result.stdout)
            if not isinstance(data, dict):
                raise RuntimeError(f"Expected JSON object from gh api {path}")
            return data
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            stderr = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            ).strip()
            if allow_missing and MISSING_API_RE.search(stderr):
                return None
            timed_out = isinstance(exc, subprocess.TimeoutExpired)
            if delay and (timed_out or TRANSIENT_API_RE.search(stderr)):
                sleep(delay)
                continue
            detail = f": {stderr}" if stderr else ""
            raise RuntimeError(f"gh api {path} failed{detail}") from None
    raise AssertionError("unreachable")


def load_pr_event(event_path: Path) -> tuple[int, bool, str | None]:
    """Return the PR number, draft flag and body (None when the payload omits it)."""
    data: object = json.loads(event_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("pull_request"), dict):
        raise ValueError("Event payload does not contain pull_request metadata")
    pr = data["pull_request"]
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("Invalid pull_request.number in event payload")
    body: str | None = None
    if "body" in pr:
        body = pr["body"] if isinstance(pr["body"], str) else ""
    return number, bool(pr.get("draft", False)), body


def classify_pull_request(
    *,
    pr_number: int,
    event_draft: bool,
    repository: str,
    fetch_pr: Callable[[int], dict[str, Any]],
    fetch_issue: Callable[[int], dict[str, Any] | None],
    event_body: str | None = None,
) -> PolicyDecision:
    if event_draft:
        return PolicyDecision(status="skip-draft")
    # Most PRs close no issue; skip the API calls when the event body says so.
    if event_body is not None and not parse_closing_issues(event_body, repository):
        return PolicyDecision(status="not-applicable")
    pr = fetch_pr(pr_number)
    is_draft = bool(pr.get("draft", False))
    raw_body = pr.get("body")
    body = raw_body if isinstance(raw_body, str) else ""
    labels = _issue_label_names(pr.get("labels"))
    if is_draft:
        return PolicyDecision(status="skip-draft")
    closing = parse_closing_issues(body, repository)
    if not closing:
        return PolicyDecision(status="not-applicable")
    bug_issues = find_bug_issues(closing, fetch_issue)
    return evaluate_policy(
        is_draft=is_draft,
        pr_body=body,
        pr_labels=labels,
        bug_issues=bug_issues,
    )


def live_decision(event_path: Path, repository: str) -> PolicyDecision:
    pr_number, event_draft, event_body = load_pr_event(event_path)

    def fetch_pr(number: int) -> dict[str, Any]:
        pr = gh_api_json(f"repos/{repository}/pulls/{number}")
        if pr is None:
            raise RuntimeError(f"Pull request #{number} not found")
        return pr

    def fetch_issue(number: int) -> dict[str, Any] | None:
        return gh_api_json(f"repos/{repository}/issues/{number}", allow_missing=True)

    return classify_pull_request(
        pr_number=pr_number,
        event_draft=event_draft,
        repository=repository,
        fetch_pr=fetch_pr,
        fetch_issue=fetch_issue,
        event_body=event_body,
    )
