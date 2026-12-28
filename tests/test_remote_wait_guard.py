"""Keep `sleep` polling over SSH out of tracked scripts (#3112).

A remote sleep holds an agent and a connection until it ends, and a dropped
link loses the result. See "Waits on another host" in docs/developer_setup.md.
"""

import ast
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]
SSH = re.compile(r"(?<![\w./-])ssh(?![\w./-])")
SLEEP = re.compile(r"(?<![\w.-])(?:sleep|Start-Sleep)[ \t]+[-\d$\"'{]")
_QUOTED = r"'[^']*'|\"(?:\\.|[^\"\\])*\""
# One command: quoted arguments, including multi-line ones, belong to it.
_COMMAND = re.compile(
    rf"(?<![\w./-])ssh(?![\w./-])(?:{_QUOTED}|\\\n|[^\n;&|'\"])*", re.S
)
_HEREDOC = re.compile(
    r"(?<![\w./-])ssh(?![\w./-])[^\n]*<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\s*\1\b",
    re.S,
)
_LOOP = re.compile(
    r"(?<![\w-])(?:while|until|for)\s[^\n]*?(?:;|\n)\s*do\s"
    r"(?:(?!(?<![\w-])done(?![\w-])).)*(?<![\w-])done(?![\w-])",
    re.S,
)


def shell_waits(text: str) -> set[int]:
    """Lines where a remote command sleeps, or a loop polls over SSH and sleeps."""
    text = re.sub(
        r"(?m)^\s*#.*$", lambda comment: "#" + " " * (len(comment[0]) - 1), text
    )
    found = {
        match.start() for match in _COMMAND.finditer(text) if SLEEP.search(match[0])
    }
    found |= {
        match.start() for match in _HEREDOC.finditer(text) if SLEEP.search(match[2])
    }
    found |= {
        match.start()
        for match in _LOOP.finditer(text)
        if SSH.search(match[0]) and SLEEP.search(match[0])
    }
    return {text.count("\n", 0, offset) + 1 for offset in found}


def _is_ssh(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return "ssh" in node.id.lower().split("_")
    if isinstance(node, ast.Attribute):
        return "ssh" in node.attr.lower().split("_")
    return isinstance(node, ast.Constant) and node.value == "ssh"


def python_waits(source: str) -> set[int]:
    """Lines where Python passes a remote `sleep` to SSH, or embeds such a shell command."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if shell_waits(node.value):
                found.add(node.lineno)
        elif isinstance(node, ast.Call):
            parts = [
                part
                for child in [
                    node.func,
                    *node.args,
                    *(kw.value for kw in node.keywords),
                ]
                for part in ast.walk(child)
            ]
            sleeps = any(
                isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and SLEEP.search(part.value)
                for part in parts
            )
            if sleeps and any(map(_is_ssh, parts)):
                found.add(node.lineno)
    return found


def tracked_scripts() -> Iterator[Path]:
    listed = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--",
            "*.py",
            "*.sh",
            "*.ps1",
            "*.yml",
            "*.yaml",
            "justfile",
            "pixi.toml",
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
        timeout=15,
    )
    for name in listed.stdout.decode("utf-8").split("\0"):
        path = ROOT / name
        # Fixtures may show the pattern; this file does.
        if name and "tests" not in Path(name).parts and path.is_file():
            yield path


def test_tracked_scripts_do_not_sleep_over_ssh() -> None:
    violations = []
    for path in tracked_scripts():
        text = path.read_text(encoding="utf-8")
        if "ssh" not in text.lower() or "sleep" not in text.lower():
            continue
        waits = python_waits if path.suffix == ".py" else shell_waits
        violations += [
            f"{path.relative_to(ROOT).as_posix()}:{line}" for line in waits(text)
        ]
    assert not violations, (
        "Watch remote jobs with agent-wait on the host, not sleep over SSH "
        "(docs/developer_setup.md, Waits on another host):\n"
        + "\n".join(sorted(violations))
    )


@pytest.mark.parametrize(
    "command",
    [
        "ssh host 'sleep 280; tail log'",
        'ssh -o BatchMode=yes me@host "until grep -q DONE log; do sleep 10; done"',
        "ssh host \\\n  'sleep 60'",
        "ssh host '\nwhile ! test -f PASS; do\n  sleep 5\ndone\n'",
        "ssh host <<'EOF'\nsleep 30\nEOF\n",
        "until ssh host test -f PASS; do sleep 10; done",
        "while true; do\n  ssh host cat status\n  sleep $DELAY\ndone",
    ],
)
def test_guard_finds_sleep_over_ssh(command: str) -> None:
    assert shell_waits(command)
    assert python_waits(f"run({command!r}, shell=True)")


@pytest.mark.parametrize(
    "source",
    [
        "subprocess.run([*ssh, 'sync && sleep 5'])",
        "subprocess.run(args=['ssh', 'host', 'sleep 5'])",
        "subprocess.run(['ssh', host, 'sleep 5; tail log'])",
        "self.ssh('sleep 5')",
    ],
)
def test_guard_finds_sleep_passed_to_ssh_from_python(source: str) -> None:
    assert python_waits(source) == {1}


@pytest.mark.parametrize(
    "command",
    [
        "ssh host 'exec agent-wait --timeout 2h file /data/PASS'",
        "ssh host uptime\nsleep 5",
        "ssh host uptime; sleep 5",
        "# ssh host 'sleep 5'",
        "for i in 1 2; do\n  sleep 1\ndone\nssh host true\n",
        "ssh-keygen -f key; while :; do sleep 1; done",
    ],
)
def test_guard_allows_remote_watches_and_local_sleeps(command: str) -> None:
    assert not shell_waits(command)
