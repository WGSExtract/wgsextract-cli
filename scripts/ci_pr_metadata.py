"""Check commit attribution and the metadata used for squash commits."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

AGENT_ACCOUNT = "theontho"
OID = re.compile(r"[0-9a-f]{40}")
PR_REFERENCE = re.compile(
    r"(?im)^(?:\(AI\):[ \t]*)?(?:Fixes|Closes|Resolves|Refs|Part of)[ \t]+#[1-9][0-9]*\b"
)
AI_PREFIX = re.compile(r"^\s*\(AI\):\s*", re.I)
QUEUE_REF = re.compile(r"(?:refs/heads/)?gh-readonly-queue/.+/pr-([1-9][0-9]*)-[^/\s]+")
SCISSORS = " ------------------------ >8 ------------------------"
COAUTHOR = re.compile(r"^[\s>*-]*co-authored-by:\s*(.*?)\s*<([^>]+)>\s*$", re.I)
AI_NAME = re.compile(
    r"(?:(?:github[ -]+)?copilot(?:[ -]+(?:cli|chat|coding[ -]+agent|bot))?"
    r"|claude(?:[ -]+(?:code|opus|sonnet|haiku)(?:[ -]+[\d.]+)?)?"
    r"|(?:openai[ -]+)?codex(?:[ -]+cli)?|chatgpt|gemini(?:[ -]+cli)?"
    r"|cursor(?:[ -]+agent)?|ai[ -]+bot)(?:\s*(?:\[bot\]|\(bot\)))?",
    re.I,
)
AI_EMAIL = re.compile(
    r"(?:(?:\d+\+)?(?:github-)?(?:copilot|claude(?:-code)?|codex|chatgpt|"
    r"gemini(?:-cli)?|cursor(?:agent)?)(?:[-\w]*-bot|\[bot\])?@users\.noreply\.github\.com"
    r"|(?:noreply|claude(?:-code)?|bot)@anthropic\.com"
    r"|(?:noreply|codex|bot)@openai\.com|copilot@github\.com)",
    re.I,
)
GENERATED = re.compile(r"^[\s>*-]*(?:🤖\s*)?generated\s+with\s+(.+)$", re.I)
SESSION_TRAILER = re.compile(
    r"^[\s>*-]*(?:(?:github-)?copilot|claude(?:-code)?|(?:openai-)?codex|"
    r"chatgpt|gemini(?:-cli)?|cursor|ai)-session(?:-(?:id|url|link))?\s*:",
    re.I,
)
SESSION_LINK = re.compile(
    r"https?://(?:github\.com/(?:[^/\s]+/[^/\s]+/)?copilot/"
    r"(?:agent/|coding-agent/)?(?:sessions?|tasks?)/"
    r"|claude\.ai/(?:code/(?:sessions?/|session_)|chat/)"
    r"|chatgpt\.com/codex/(?:tasks?|sessions?)/)",
    re.I,
)


def generated_with_ai(line: str) -> bool:
    match = GENERATED.match(line)
    if not match:
        return False
    credit = match[1].strip()
    link = re.match(r"\[([^\]]+)\]\(", credit)
    return AI_NAME.fullmatch((link[1] if link else credit).strip("`*_ .!")) is not None


def attribution_rule(line: str) -> str | None:
    line = AI_PREFIX.sub("", line)
    coauthor = COAUTHOR.fullmatch(line)
    if coauthor and (
        # A human first name is not enough to identify an agent.
        (coauthor[1].casefold() != "claude" and AI_NAME.fullmatch(coauthor[1]))
        or AI_EMAIL.fullmatch(coauthor[2].strip())
    ):
        return "AI-tool co-author"
    if generated_with_ai(line):
        return "Generated with AI-tool credit"
    if SESSION_TRAILER.match(line) or SESSION_LINK.search(line):
        return "AI-tool session trailer or link"
    return None


def attribution(text: str, source: str, *, queued: bool = False) -> list[str]:
    errors = []
    trailer_block = False
    for number, line in enumerate(text.splitlines(), start=1):
        trailer_block |= queued and line == "---------"
        rule = attribution_rule(line)
        if rule is None:
            continue
        finding = f"{source}, line {number}: remove {rule}"
        if trailer_block:
            finding += (
                "; these come from branch commits; reword them (git rebase -i / filter) "
                "and push. See docs/ci_routing.md#cleaning-legacy-agent-commits "
                "for the strip-attribution helper."
            )
        errors.append(finding)
    return errors


def field(value: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            raise ValueError(f"missing metadata field: {key}")
        value = value[key]
    return value


def string(value: object, *keys: str) -> str:
    result = field(value, *keys)
    if not isinstance(result, str):
        raise ValueError(f"expected a string for {keys[-1]}")
    return result


def oid(value: object, *keys: str) -> str:
    result = string(value, *keys)
    if not OID.fullmatch(result):
        raise ValueError(f"invalid commit SHA for {keys[-1]}")
    return result


def read_json(path: Path) -> object:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    return value


def is_merge_group(event: object) -> bool:
    return isinstance(event, dict) and "merge_group" in event


def pr_number(event: object) -> int:
    if is_merge_group(event):
        ref = QUEUE_REF.fullmatch(string(event, "merge_group", "head_ref"))
        if not ref:
            raise ValueError("cannot identify the PR in the merge queue ref")
        return int(ref[1])
    number = field(event, "pull_request", "number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("invalid PR number")
    return number


def queue_message(event: object, number: int) -> str:
    head = oid(event, "merge_group", "head_sha")
    message = subprocess.check_output(
        ["git", "log", "-1", "--format=%B", head, "--"], encoding="utf-8"
    )
    title, separator, body = message.partition("\n")
    return title.removesuffix(f" (#{number})") + separator + body


def agent_author(user: object) -> bool:
    return user is not None and string(user, "login").casefold() == AGENT_ACCOUNT


def complete_capped_commits(
    event: object, head: str, count: int, api_commits: dict[str, str]
) -> dict[str, str]:
    """GitHub caps PR commit nodes at 250 even when totalCount is larger."""
    shallow = subprocess.check_output(
        ["git", "rev-parse", "--is-shallow-repository"], encoding="utf-8"
    ).strip()
    if shallow != "false":
        raise ValueError(
            "Full Git history is required for capped PR commits (shallow checkout)"
        )
    base = oid(event, "pull_request", "base", "sha")
    log = subprocess.check_output(
        ["git", "log", "--format=%H%x00%B%x00", f"{base}..{head}", "--"],
        encoding="utf-8",
    )
    fields = log.split("\0")
    commits: dict[str, str] = {}
    for sha, message in zip(fields[::2], fields[1::2], strict=False):
        sha = sha.strip()
        if not OID.fullmatch(sha) or sha in commits:
            raise ValueError("Invalid Git commit history for capped PR")
        commits[sha] = message
    if len(commits) != count or head not in commits:
        raise ValueError(
            "Git commit count does not match GitHub's reported PR count/head"
        )
    for sha, message in api_commits.items():
        if sha not in commits or commits[sha].rstrip("\n") != message.rstrip("\n"):
            raise ValueError(f"API commit does not match Git: {sha}")
    return commits


def ready_pr(event: object, pages: object, number: int) -> list[str]:
    expected_head = oid(event, "pull_request", "head", "sha")
    if not isinstance(pages, list) or not pages:
        raise ValueError("no PR metadata pages")
    commits: dict[str, str] = {}
    metadata = None
    for index, page in enumerate(pages):
        pr = field(page, "data", "repository", "pullRequest")
        if field(pr, "number") != number or oid(pr, "headRefOid") != expected_head:
            raise ValueError(
                "PR number or head changed; run checks on the current head"
            )
        if not agent_author(field(pr, "author")):
            if metadata is not None:
                raise ValueError("PR author changed while reading commit pages")
            return []
        labels = field(pr, "labels", "nodes")
        if not isinstance(labels, list):
            raise ValueError("invalid PR labels")
        human = any(
            string(label, "name").casefold() == "human-authored" for label in labels
        )
        current = (
            string(pr, "title"),
            string(pr, "body"),
            human,
            field(pr, "commits", "totalCount"),
        )
        if metadata is not None and current != metadata:
            raise ValueError("PR metadata changed while reading commit pages")
        metadata = current
        nodes = field(pr, "commits", "nodes")
        if not isinstance(nodes, list) or field(
            pr, "commits", "pageInfo", "hasNextPage"
        ) is not (index + 1 < len(pages)):
            raise ValueError("incomplete PR commit pagination")
        for node in nodes:
            commit = field(node, "commit")
            sha = oid(commit, "oid")
            if sha in commits:
                raise ValueError("duplicate PR commit in paginated response")
            commits[sha] = string(commit, "message")
    if (
        metadata is not None
        and type(metadata[3]) is int
        and metadata[3] > 250
        and len(commits) == 250
    ):
        commits = complete_capped_commits(event, expected_head, metadata[3], commits)
    if metadata is None or metadata[3] != len(commits) or expected_head not in commits:
        raise ValueError("PR commits do not cover the expected head")
    title, body, human, _ = metadata
    errors = attribution(title, "PR title") + attribution(body, "PR body")
    for sha, message in commits.items():
        errors.extend(attribution(message, f"branch commit {sha[:12]}"))
    if human:
        return errors
    return errors + agent_body_format(body)


def agent_body_format(body: str) -> list[str]:
    errors = []
    if not body.startswith("(AI):"):
        errors.append("PR body: start with (AI):")
    if not PR_REFERENCE.search(body):
        errors.append(
            "PR body: start a line with an issue reference "
            "(Fixes, Closes, Resolves, Refs, or Part of #N)"
        )
    return errors


def draft_pr(title: str, body: str, base: str | None) -> list[str]:
    """Apply the ready-PR checks to a local draft before `gh pr create`."""
    errors = attribution(title, "PR title") + attribution(body, "PR body")
    if base is not None:
        log = subprocess.check_output(
            ["git", "log", "--format=%H%x00%B%x00", f"{base}..HEAD", "--"],
            encoding="utf-8",
        )
        fields = log.split("\0")
        for sha, message in zip(fields[::2], fields[1::2], strict=False):
            errors.extend(attribution(message, f"branch commit {sha.strip()[:12]}"))
    return errors + agent_body_format(body)


def pull_request(event: object, pr: object) -> list[str]:
    number = pr_number(event)
    if not is_merge_group(event):
        return ready_pr(event, pr, number)
    if field(pr, "number") != number:
        raise ValueError("PR metadata does not match the requested PR")
    if not agent_author(field(pr, "user")):
        return []
    return attribution(
        queue_message(event, number), "queued squash commit", queued=True
    )


def commit_text(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    config = subprocess.run(
        ["git", "config", "--get-regexp", r"^core\.comment(char|string)$"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if config.returncode not in (0, 1):
        config.check_returncode()
    values = config.stdout.splitlines()
    prefix = values[-1].partition(" ")[2] if values else "#"
    if prefix == "auto":
        # A verbose commit records Git's auto-selected prefix in the delimiter.
        markers = {char + SCISSORS: char for char in "#;@!$%^&|:"}
        prefix = next((markers[line] for line in lines if line in markers), "#")
    message = []
    for line in lines:
        if line == prefix + SCISSORS:
            break
        # Keep line numbers stable for diagnostics.
        message.append("" if prefix and line.startswith(prefix) else line)
    return "\n".join(message)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("commit-message").add_argument("message", type=Path)
    commands.add_parser("strip-attribution")
    commands.add_parser("pr-number").add_argument("event", type=Path)
    pr = commands.add_parser("pull-request")
    pr.add_argument("event", type=Path)
    pr.add_argument("metadata", type=Path)
    draft = commands.add_parser(
        "pr-body", help="Check a local PR body file before opening the PR."
    )
    draft.add_argument("body", type=Path)
    draft.add_argument("--title", default="")
    draft.add_argument("--base", help="Also check commit messages in BASE..HEAD.")
    args = parser.parse_args(argv)
    try:
        if args.command == "commit-message":
            errors = attribution(commit_text(args.message), "commit message")
        elif args.command == "strip-attribution":
            sys.stdout.writelines(
                line
                for line in sys.stdin
                if attribution_rule(line.rstrip("\r\n")) is None
            )
            return 0
        elif args.command == "pr-body":
            body = args.body.read_text(encoding="utf-8")
            errors = draft_pr(args.title, body, args.base)
        elif args.command == "pr-number":
            print(pr_number(read_json(args.event)))
            return 0
        else:
            errors = pull_request(read_json(args.event), read_json(args.metadata))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Cannot validate commit/PR metadata: {exc}", file=sys.stderr)
        return 1
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
