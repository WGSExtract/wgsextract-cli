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


def attribution(text: str, source: str) -> list[str]:
    errors = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = AI_PREFIX.sub("", line)
        coauthor = COAUTHOR.fullmatch(line)
        if coauthor and (
            # A human first name is not enough to identify an agent.
            (coauthor[1].casefold() != "claude" and AI_NAME.fullmatch(coauthor[1]))
            or AI_EMAIL.fullmatch(coauthor[2].strip())
        ):
            rule = "AI-tool co-author"
        elif generated_with_ai(line):
            rule = "Generated with AI-tool credit"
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


def queue_message(event: object, number: int) -> tuple[str, str]:
    head = oid(event, "merge_group", "head_sha")
    message = subprocess.check_output(
        ["git", "log", "-1", "--format=%B", head, "--"], encoding="utf-8"
    )
    title, _, body = message.partition("\n")
    suffix = f" (#{number})"
    if not title.endswith(suffix):
        raise ValueError(f"merge queue commit subject does not end with (#{number})")
    return title.removesuffix(suffix), body.lstrip("\n")


def pull_request(event: object, pr: object) -> list[str]:
    number = pr_number(event)
    if field(pr, "number") != number:
        raise ValueError("PR metadata does not match the requested PR")
    user = field(pr, "user")
    if user is None or string(user, "login").casefold() != AGENT_ACCOUNT:
        return []
    if is_merge_group(event):
        title, body = queue_message(event, number)
    else:
        if oid(pr, "head", "sha") != oid(event, "pull_request", "head", "sha"):
            raise ValueError("PR head changed; run checks on the current head")
        title = string(pr, "title")
        body = "" if field(pr, "body") is None else string(pr, "body")
    errors = attribution(title, "PR title") + attribution(body, "PR body")
    labels = field(pr, "labels")
    if not isinstance(labels, list):
        raise ValueError("invalid PR labels")
    if any(string(label, "name").casefold() == "human-authored" for label in labels):
        return errors
    if not body.startswith("(AI):"):
        errors.append("PR body: start with (AI):")
    if not PR_REFERENCE.search(body):
        errors.append(
            "PR body: start a line with an issue reference "
            "(Fixes, Closes, Resolves, Refs, or Part of #N)"
        )
    return errors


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
    commands.add_parser("pr-number").add_argument("event", type=Path)
    pr = commands.add_parser("pull-request")
    pr.add_argument("event", type=Path)
    pr.add_argument("metadata", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "commit-message":
            errors = attribution(commit_text(args.message), "commit message")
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
