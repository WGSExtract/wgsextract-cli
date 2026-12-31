"""PR-body, label and GitHub API policy logic for the bugfix red->green check."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import sleep
from typing import Any, Literal

from scripts.ci_pr_metadata import field, pr_number, queue_message, string
from scripts.pr_checks_ready import current_ready_run

BUG_LABEL = "bug"
EXEMPT_LABEL = "no-regression-test"
EXEMPT_LABEL_OWNER = "theontho"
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
    "error-unapproved-exemption",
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
        return self.status == "run"

    def fingerprint(self) -> str:
        """Bind the final PR verdict to the live policy that routed its jobs."""
        data = json.dumps((self.status, self.bug_issues, self.reason))
        return hashlib.sha256(data.encode()).hexdigest()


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
    """Return sorted same-repository closing references from a body or commit message."""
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


def _label_names(labels: object) -> list[str]:
    if not isinstance(labels, list):
        raise ValueError("Expected a GitHub labels list")
    names: list[str] = []
    for item in labels:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ValueError("Expected a GitHub label object with a name")
        names.append(item["name"])
    return names


def issues_phrase(bug_issues: Sequence[int]) -> str:
    if not bug_issues:
        return "a bug issue"
    return "bug issue(s) " + ", ".join(f"#{n}" for n in sorted(set(bug_issues)))


def find_bug_issues(
    issue_numbers: Sequence[int],
    fetch_issue: Callable[[int], dict[str, Any]],
) -> tuple[int, ...]:
    """Return the subset of referenced issue numbers carrying the `bug` label."""
    bugs: list[int] = []
    for number in sorted(set(issue_numbers)):
        issue = fetch_issue(number)
        if "pull_request" in issue:
            continue
        labels = _label_names(issue.get("labels"))
        if any(label.casefold() == BUG_LABEL for label in labels):
            bugs.append(number)
    return tuple(bugs)


def evaluate_policy(
    *,
    is_draft: bool,
    pr_body: str,
    pr_labels: Sequence[str],
    bug_issues: Sequence[int],
    exemption_approved: Callable[[], bool],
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
            if exemption_approved():
                return PolicyDecision(status="exempt", bug_issues=bugs, reason=reason)
            return PolicyDecision(
                status="error-unapproved-exemption",
                bug_issues=bugs,
                error=f"Only the '{EXEMPT_LABEL_OWNER}' account may apply "
                f"'{EXEMPT_LABEL}'. After documenting the evidence, have the "
                "owner or an owner-account agent apply the label.",
            )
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


def gh_api_json(path: str, *fields: str, paginate: bool = False) -> Any:
    args = ["api", path, *fields]
    if paginate:
        args.extend(("--paginate", "--slurp"))
    data: object = gh_json(*args)
    if not isinstance(data, list if paginate else dict):
        raise ValueError(f"Unexpected JSON response from gh api {path}")
    return data


def gh_json(*args: str) -> Any:
    """Read GitHub JSON with bounded transient retries; lookup failures are fatal."""
    for delay in (1, 2, 0):
        try:
            result = subprocess.run(
                ["gh", *args],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            return json.loads(result.stdout)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            stderr = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            ).strip()
            timed_out = isinstance(exc, subprocess.TimeoutExpired)
            if delay and (timed_out or TRANSIENT_API_RE.search(stderr)):
                sleep(delay)
                continue
            detail = f": {stderr}" if stderr else ""
            raise RuntimeError(f"gh {' '.join(args[:2])} failed{detail}") from None
    raise AssertionError("unreachable")


def load_pr_event(event_path: Path) -> tuple[int, bool]:
    data: object = json.loads(event_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("pull_request"), dict):
        raise ValueError("Event payload does not contain pull_request metadata")
    pr = data["pull_request"]
    number, draft = pr.get("number"), pr.get("draft")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("Invalid pull_request.number in event payload")
    if not isinstance(draft, bool):
        raise ValueError("Invalid pull_request.draft in event payload")
    return number, draft


def exemption_label_approved(pages: Sequence[object]) -> bool:
    """Require the latest label event to be the owner applying the exemption."""
    approved = False
    for page in pages:
        if not isinstance(page, list):
            raise ValueError("Expected a page of GitHub issue events")
        for event in page:
            if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                raise ValueError("Expected a GitHub issue event")
            kind = event["event"]
            if kind not in {"labeled", "unlabeled"}:
                continue
            if EXEMPT_LABEL not in (
                name.casefold() for name in _label_names([event.get("label")])
            ):
                continue
            actor = event.get("actor")
            approved = (
                kind == "labeled"
                and isinstance(actor, dict)
                and isinstance(actor.get("login"), str)
                and actor["login"].casefold() == EXEMPT_LABEL_OWNER
            )
    return approved


def classify_pull_request(
    *,
    pr_number: int,
    repository: str,
    fetch_pr: Callable[[int], dict[str, Any]],
    fetch_issue: Callable[[int], dict[str, Any]],
    exemption_approved: Callable[[], bool],
    linked_issues: Sequence[int] = (),
    queued_message: str = "",
) -> PolicyDecision:
    pr = fetch_pr(pr_number)
    if "body" not in pr or not (pr["body"] is None or isinstance(pr["body"], str)):
        raise ValueError(f"Missing or invalid body for PR #{pr_number}")
    body = pr["body"] or ""
    closing = [
        *linked_issues,
        *parse_closing_issues(body, repository),
        *parse_closing_issues(queued_message, repository),
    ]
    if not closing:
        return PolicyDecision(status="not-applicable")
    bug_issues = find_bug_issues(closing, fetch_issue)
    return evaluate_policy(
        is_draft=False,
        pr_body=body,
        pr_labels=_label_names(pr.get("labels")),
        bug_issues=bug_issues,
        exemption_approved=exemption_approved,
    )


def live_decision(event_path: Path, repository: str) -> PolicyDecision:
    number, event_draft = load_pr_event(event_path)
    if event_draft:
        return PolicyDecision(status="skip-draft")
    return _classify_live(repository, number)


def _linked_closing_issues(repository: str, number: int) -> list[int]:
    """Read manually linked issues; body keywords are parsed separately."""
    owner, name = repository.split("/")
    query = """
    query($owner:String!, $name:String!, $number:Int!, $endCursor:String) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          closingIssuesReferences(first:100, after:$endCursor, userLinkedOnly:true) {
            nodes { number repository { nameWithOwner } }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }
    """
    pages = gh_api_json(
        "graphql",
        "-f",
        f"query={query}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"number={number}",
        paginate=True,
    )
    if not pages:
        raise ValueError(f"No closing issue reference pages for PR #{number}")
    issues: list[int] = []
    for page in pages:
        nodes = field(
            page,
            "data",
            "repository",
            "pullRequest",
            "closingIssuesReferences",
            "nodes",
        )
        if not isinstance(nodes, list):
            raise ValueError(f"Invalid closing issue references for PR #{number}")
        for issue in nodes:
            if (
                string(issue, "repository", "nameWithOwner").casefold()
                != repository.casefold()
            ):
                continue
            issue_number = field(issue, "number")
            if type(issue_number) is not int or issue_number < 1:
                raise ValueError(f"Invalid closing issue number for PR #{number}")
            issues.append(issue_number)
    return issues


def _classify_live(
    repository: str, number: int, *, queued_message: str = ""
) -> PolicyDecision:
    return classify_pull_request(
        pr_number=number,
        repository=repository,
        fetch_pr=lambda pr: gh_api_json(f"repos/{repository}/pulls/{pr}"),
        fetch_issue=lambda issue: gh_api_json(f"repos/{repository}/issues/{issue}"),
        exemption_approved=lambda: exemption_label_approved(
            gh_api_json(f"repos/{repository}/issues/{number}/events", paginate=True)
        ),
        linked_issues=_linked_closing_issues(repository, number),
        queued_message=queued_message,
    )


def has_required_replay(job_pages: Sequence[dict[str, Any]]) -> bool:
    """Reject a skipped replay and old advisory jobs that hid step failures."""
    succeeded = {
        job["name"]: job
        for page in job_pages
        for job in page["jobs"]
        if job["conclusion"] == "success"
    }
    steps = {
        step["name"]
        for step in succeeded.get("Bugfix red-green", {}).get("steps", [])
        if step["conclusion"] == "success"
    }
    # The advisory job had no 'Require changed test targets' step.
    return (
        "required" in succeeded
        and {
            "Require changed test targets",
            "Verify changed tests fail on the parent and pass on head",
        }
        <= steps
    )


def check_queued_bugfix(event_path: Path, repository: str) -> PolicyDecision:
    """Revalidate a queue entry without replaying on the stacked merge tree."""
    event = json.loads(event_path.read_text(encoding="utf-8"))
    number = pr_number(event)
    decision = _classify_live(
        repository, number, queued_message=queue_message(event, number)
    )
    if decision.error:
        raise ValueError(decision.error)
    if decision.required:
        run_id, _ = current_ready_run(number, repository, read_json=gh_json)
        if run_id is None or not has_required_replay(
            gh_api_json(
                f"repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page=100",
                paginate=True,
            )
        ):
            raise ValueError(
                f"Queued PR #{number} closes {issues_phrase(decision.bug_issues)}, "
                "but its current head has no successful required bugfix replay. "
                "Re-run all PR checks before re-enqueueing."
            )
    return decision
