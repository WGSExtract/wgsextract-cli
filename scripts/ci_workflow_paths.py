"""Evaluate GitHub's workflow path filters locally."""

from __future__ import annotations

import re
from pathlib import Path


def github_glob_matches(path: str, pattern: str) -> bool:
    """Evaluate the *, ** subset used here, including root files and dotfiles."""
    assert not any(char in pattern for char in "?[]+\\"), (
        f"Unsupported GitHub filter pattern: {pattern!r}"
    )
    expression = ""
    index = 0
    while index < len(pattern):
        if pattern[index : index + 3] == "**/":
            expression += "(?:.*/)?"
            index += 3
        elif pattern[index : index + 2] == "**":
            expression += ".*"
            index += 2
        elif pattern[index] == "*":
            expression += "[^/]*"
            index += 1
        else:
            expression += re.escape(pattern[index])
            index += 1
    return re.fullmatch(expression, path) is not None


def github_paths_select(paths: list[str], patterns: list[str]) -> bool:
    """GitHub paths are ordered: the last matching pattern decides per file."""
    for path in paths:
        selected = False
        for pattern in patterns:
            if github_glob_matches(path, pattern.removeprefix("!")):
                selected = not pattern.startswith("!")
        if selected:
            return True
    return False


def pull_request_triggers(workflow: Path, paths: list[str]) -> bool:
    """Whether a PR changing these paths starts a workflow with a paths filter."""
    import yaml

    # YAML 1.1 reads the bare key `on` as true.
    events = yaml.safe_load(workflow.read_text(encoding="utf-8"))[True]
    return github_paths_select(paths, events["pull_request"]["paths"])
