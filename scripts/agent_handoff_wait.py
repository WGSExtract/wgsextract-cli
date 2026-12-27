#!/usr/bin/env python3
"""Hand a CI or job wait to the supervisor instead of blocking on it.

Records a watch command and a resume trigger in out/ISSUE/handoff.md, prints
both and exits at once: it never waits or contacts GitHub. Copy the printed
lines into the final reply and end the turn; the supervisor launches the
command. See "Agent handoffs" in docs/developer_setup.md.

  python scripts/agent_handoff_wait.py run 123 --issue 45 --then "fix failures"
  python scripts/agent_handoff_wait.py pr-checks 67 --issue 45 --then "..."
  python scripts/agent_handoff_wait.py systemd job.service --host HOST --issue 45 --then "..."
  python scripts/agent_handoff_wait.py check --issue 45
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "WGSExtract/wgsextract-cli"
WAIT = "Wait handed to supervisor:"
THEN = "Resume when it ends:"
GITHUB = {
    "run": ("run", ()),
    "pr-checks": ("pr", ("--checks",)),
    "pr-merged": ("pr", ("--state", "MERGED")),
}
JOBS = ("systemd", "launchd", "pid", "pidfile", "lease", "file")
# A dead link must end the wait; agent-wait's own timeout runs on the host.
SSH = "ssh -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=4".split()
# Non-login shells on macOS leave out the directory agent-wait installs to.
REMOTE_PATH = 'PATH="$HOME/.local/bin:$PATH"'


def watch_command(
    kind: str,
    target: str,
    *,
    timeout: str = "2h",
    repo: str = REPOSITORY,
    host: str | None = None,
) -> str:
    """The attached command the supervisor launches for one wait."""
    command = ["agent-wait", "--timeout", timeout]
    if kind in GITHUB:
        if host:
            raise ValueError(f"{kind} watches GitHub; leave out --host")
        if not target.isdecimal():
            raise ValueError(f"{kind} needs a number, not {target!r}")
        event, options = GITHUB[kind]
        return "exec " + shlex.join([*command, event, target, "-R", repo, *options])
    if kind in ("file", "pidfile"):
        if host and not target.startswith("/"):
            raise ValueError(f"{kind} on another host needs an absolute path")
        # The supervisor runs this from another worktree.
        target = target if host else str(Path(target).resolve())
    watch = "exec " + shlex.join([*command, kind, target])
    if host is None:
        return watch
    if not re.fullmatch(r"\w[\w.@-]*", host):
        raise ValueError(f"Invalid host {host!r}")
    return "exec " + shlex.join([*SSH, host, f"{REMOTE_PATH} {watch}"])


def record(path: Path, command: str, then: str) -> str:
    """Replace the wait in a handoff file, keeping everything else in it."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    kept = [line for line in lines if not line.startswith((WAIT, THEN))]
    while kept and not kept[-1].strip():
        kept.pop()
    # A blank line between them keeps Markdown from joining the two fields.
    wait = f"{WAIT} `{command}`\n\n{THEN} {then}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join([*kept, "", wait]) if kept else wait,
        encoding="utf-8",
        newline="\n",
    )
    return wait


def problem(text: str) -> str | None:
    """Why a handoff cannot be accepted, or None if its wait is usable."""
    waits = [line for line in text.splitlines() if line.startswith(WAIT)]
    if len(waits) != 1:
        return f'expected one "{WAIT}" line, found {len(waits)}'
    value = waits[0].removeprefix(WAIT).strip().strip("`")
    if value.rstrip(".").casefold() == "none":
        return None
    if not re.match(r"exec (?:agent-wait|ssh) ", value) or not re.search(
        r"\bagent-wait --timeout \d", value
    ):
        return "the wait is neither `none` nor a bounded `exec agent-wait` command"
    if not re.search(rf"^{re.escape(THEN)}[ \t]*\S", text, re.M):
        return f'the wait has no "{THEN}" line'
    return None


def main(argv: list[str] | None = None, *, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("kind", choices=[*GITHUB, *JOBS, "check"])
    parser.add_argument("target", nargs="?", help="run, PR, unit, PID, lease or path")
    parser.add_argument("--issue", required=True, help="names out/ISSUE/handoff.md")
    parser.add_argument("--then", help="what to do when the wait ends")
    parser.add_argument("--host", help="SSH host (macOS or Linux) running the job")
    parser.add_argument("--timeout", default="2h", help="default: %(default)s")
    parser.add_argument("--repo", default=REPOSITORY, help="default: %(default)s")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\w[\w.-]*", args.issue):
        parser.error("--issue must be an issue number or a short name")
    path = root / "out" / args.issue / "handoff.md"
    if args.kind == "check":
        if not path.is_file():
            reason: str | None = "no handoff file"
        else:
            reason = problem(path.read_text(encoding="utf-8"))
        print(f"{path}: {reason or 'OK'}")
        return 1 if reason else 0
    if not args.target or not (args.then or "").strip():
        parser.error("a wait needs a target and --then")
    if not re.fullmatch(r"[1-9]\d*[smhd]", args.timeout):
        parser.error("--timeout must be a duration such as 90m or 2h")
    try:
        command = watch_command(
            args.kind,
            args.target,
            timeout=args.timeout,
            repo=args.repo,
            host=args.host,
        )
    except ValueError as error:
        parser.error(str(error))
    print(record(path, command, " ".join(args.then.split())), end="")
    print(f"Recorded in {path}. Copy both lines into your reply and end the turn.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
