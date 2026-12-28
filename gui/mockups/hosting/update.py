#!/usr/bin/env python3
"""Fast-forward the dedicated app checkout, switch to main after merge, restart."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


def restart(domain: str) -> None:
    subprocess.run(
        ["/bin/launchctl", "kickstart", "-k", domain + "/org.wgsextract.mockups"],
        check=True,
    )


def update(root: Path, domain: str) -> None:
    app = root / "app"

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(app), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout.strip()

    if git("status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("app has local edits; refusing automatic update")
    branch = git("branch", "--show-current")
    git("fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
    merged = (
        subprocess.run(
            [
                "git",
                "-C",
                str(app),
                "merge-base",
                "--is-ancestor",
                "HEAD",
                "refs/remotes/origin/main",
            ],
            check=False,
        ).returncode
        == 0
    )
    if branch != "main" and not merged:
        revision = git("rev-parse", "HEAD")
        query = urlencode(
            {"head": "WGSExtract:" + branch, "state": "closed", "base": "main"}
        )
        try:
            with urlopen(
                "https://api.github.com/repos/WGSExtract/wgsextract-cli/pulls?" + query,
                timeout=20,
            ) as response:
                for pr in json.load(response):
                    if (
                        not pr.get("merged_at")
                        or pr.get("base", {}).get("ref") != "main"
                    ):
                        continue
                    if pr.get("head", {}).get("sha") == revision:
                        merged = True
                        break
                    number = pr.get("number")
                    if not isinstance(number, int) or number <= 0:
                        continue
                    # A host may miss the final push before a squash merge and
                    # branch deletion. PR refs retain that merged tip.
                    git("fetch", "--quiet", "origin", f"refs/pull/{number}/head")
                    if git("rev-parse", "FETCH_HEAD") != pr.get("head", {}).get("sha"):
                        continue
                    if (
                        subprocess.run(
                            [
                                "git",
                                "-C",
                                str(app),
                                "merge-base",
                                "--is-ancestor",
                                revision,
                                "FETCH_HEAD",
                            ],
                            check=False,
                        ).returncode
                        == 0
                    ):
                        merged = True
                        break
        except OSError as err:
            print("merge-status check unavailable:", err, flush=True)
    if branch != "main" and merged:
        exists = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(app),
                    "show-ref",
                    "--verify",
                    "--quiet",
                    "refs/heads/main",
                ],
                check=False,
            ).returncode
            == 0
        )
        if exists:
            git("checkout", "main")
            git("merge", "--ff-only", "refs/remotes/origin/main")
        else:
            git("checkout", "-b", "main", "refs/remotes/origin/main")
    elif branch == "main":
        git("merge", "--ff-only", "refs/remotes/origin/main")
    else:
        git("fetch", "--quiet", "origin", branch)
        git("merge", "--ff-only", "FETCH_HEAD")
    revision = git("rev-parse", "HEAD")
    marker = root / "app-restarted.sha"
    restarted = marker.read_text("utf-8").strip() if marker.exists() else ""
    if restarted != revision:
        restart(domain)
        pending = marker.with_suffix(".partial")
        pending.write_text(revision + "\n", encoding="utf-8")
        pending.replace(marker)
    print(
        "app",
        git("rev-parse", "--short", "HEAD"),
        git("branch", "--show-current"),
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "mockup-server")
    parser.add_argument("--domain", help="launchd domain (default: user/<current UID>)")
    args = parser.parse_args()
    update(args.root, args.domain or f"user/{os.getuid()}")
