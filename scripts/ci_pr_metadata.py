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
    r"(?im)^(?:Fixes|Refs)[ \t]+#[1-9][0-9]*(?:[ \t]+\([^\r\n]+\))?[ \t]*\r?$"
)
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
GENERATED = re.compile(r"^[\s>*-]*(?:🤖\s*)?generated\s+with\b", re.I)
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


def attribution(text: str, source: str) -> list[str]:
    errors = []
    for number, line in enumerate(text.splitlines(), start=1):
        coauthor = COAUTHOR.fullmatch(line)
        if coauthor and (
            # A human first name is not enough to identify an agent.
            (coauthor[1].casefold() != "claude" and AI_NAME.fullmatch(coauthor[1]))
            or AI_EMAIL.fullmatch(coauthor[2].strip())
        ):
            rule = "AI-tool co-author"
        elif GENERATED.match(line):
            rule = "Generated with credit"
        elif SESSION_TRAILER.match(line) or SESSION_LINK.search(line):
            rule = "AI-tool session trailer or link"
        else:
            continue
        errors.append(f"{source}, line {number}: remove {rule}")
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


def pull_request(event: object, pages: object) -> list[str]:
    expected_head = oid(event, "pull_request", "head", "sha")
    expected_number = field(event, "pull_request", "number")
    if not isinstance(pages, list) or not pages:
        raise ValueError("no PR metadata pages")
    commits: dict[str, str] = {}
    metadata = None
    for index, page in enumerate(pages):
        pr = field(page, "data", "repository", "pullRequest")
        if (
            field(pr, "number") != expected_number
            or oid(pr, "headRefOid") != expected_head
        ):
            raise ValueError(
                "PR number or head changed; run checks on the current head"
            )
        author = field(pr, "author")
        login = string(author, "login") if author is not None else ""
        count = field(pr, "commits", "totalCount")
        current = (login, string(pr, "title"), string(pr, "body"), count)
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
    if metadata is None or metadata[3] != len(commits) or expected_head not in commits:
        raise ValueError("PR commits do not cover the expected head")
    login, title, body, _ = metadata
    errors = attribution(title, "PR title") + attribution(body, "PR body")
    for sha, message in commits.items():
        errors.extend(attribution(message, f"commit {sha[:12]}"))
    if login.casefold() == AGENT_ACCOUNT:
        if not body.startswith("(AI):"):
            errors.append("PR body: start with (AI):")
        if not PR_REFERENCE.search(body):
            errors.append(
                "PR body: add an issue reference on its own line (Fixes #N or Refs #N)"
            )
    return errors


def merge_group(event: object) -> list[str]:
    """Inspect only the commits newly introduced by this queue group."""
    base = oid(event, "merge_group", "base_sha")
    head = oid(event, "merge_group", "head_sha")
    log = subprocess.check_output(
        ["git", "log", "-z", "--format=%H%x00%B", f"{base}..{head}", "--"],
        encoding="utf-8",
        errors="replace",
    )
    fields = log.removesuffix("\0").split("\0")
    if not log or len(fields) % 2:
        raise ValueError("cannot read the merge group's commit messages")
    return [
        finding
        for sha, message in zip(fields[::2], fields[1::2], strict=True)
        for finding in attribution(message, f"queue commit {sha[:12]}")
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("commit-message").add_argument("message", type=Path)
    pr = commands.add_parser("pull-request")
    pr.add_argument("event", type=Path)
    pr.add_argument("pages", type=Path)
    commands.add_parser("merge-group").add_argument("event", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "commit-message":
            errors = attribution(
                args.message.read_text(encoding="utf-8"), "commit message"
            )
        elif args.command == "pull-request":
            errors = pull_request(read_json(args.event), read_json(args.pages))
        else:
            errors = merge_group(read_json(args.event))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Cannot validate commit/PR metadata: {exc}", file=sys.stderr)
        return 1
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
