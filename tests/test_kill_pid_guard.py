"""Repo-wide static guard against unguarded process-group kills (#2711).

Calling ``os.killpg(1, sig)`` or ``kill(-1, sig)`` signals every process owned
by the current user (wiping out ``systemd --user`` on Linux), and ``killpg(0, sig)``
or JS ``process.kill(-undefined, sig)`` (``NaN -> 0``) signals our own process
group. Every POSIX process-group kill across Python, Go, and JS/TS must go
through the canonical safe-kill helpers that reject non-integers and ``<= 1``.
"""

from __future__ import annotations

import os
import re
import signal
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts import safe_kill as script_safe_kill

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("src", "scripts", "daemon", "gui", "tests")
SKIP_DIRS = frozenset(
    {
        ".git",
        ".pixi",
        ".pytest_cache",
        ".svelte-kit",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "out",
        "target",
        "tmp",
    }
)

PYTHON_EXTS = frozenset({".py"})
GO_EXTS = frozenset({".go"})
JS_TS_EXTS = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".svelte"})

_PY_FORBIDDEN = re.compile(r"\bos\s*\.\s*(?:killpg\s*\(|kill\s*\(\s*-)")
_GO_FORBIDDEN = re.compile(r"\b(?:syscall|unix)\s*\.\s*Kill\s*\(\s*-")
_JS_FORBIDDEN = re.compile(r"\bprocess\s*\.\s*kill\s*\(\s*-")

CANONICAL_HELPERS: dict[str, tuple[str, ...]] = {
    "src/wgsextract_cli/core/process_registry.py": (
        "def safe_killpg(",
        "type(value) is int and value > 1",
    ),
    "scripts/safe_kill.py": (
        "def safe_killpg(",
        "type(value) is int and value > 1",
    ),
    "scripts/ci_certify_ssh.py": (
        "def safe_killpg(pgid, sig):",
        "type(pgid) is not int or pgid <= 1",
    ),
    "daemon/internal/runner/proctree_unix.go": (
        "func SafeKillProcessGroup(",
        "pgid <= 1",
    ),
    "gui/next/tests/vite-cache.mjs": (
        "export function safeKillProcessGroup(",
        "!Number.isInteger(pid) || pid <= 1",
    ),
    "gui/app/scripts/viewer-process-groups.mjs": (
        "export function safeKillProcessGroup(",
        "!Number.isInteger(group) || group <= 1",
    ),
}


def _strip_line_comment(line: str, ext: str) -> str:
    if ext in PYTHON_EXTS:
        stripped = line.lstrip()
        return "" if stripped.startswith("#") else line
    stripped = line.lstrip()
    return "" if stripped.startswith("//") else line


def _scan_text(rel_path: str, text: str, ext: str) -> list[str]:
    if ext in PYTHON_EXTS:
        pattern = _PY_FORBIDDEN
    elif ext in GO_EXTS:
        pattern = _GO_FORBIDDEN
    elif ext in JS_TS_EXTS:
        pattern = _JS_FORBIDDEN
    else:
        return []

    findings: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        code = _strip_line_comment(raw_line, ext)
        if code and pattern.search(code):
            findings.append(f"{rel_path}:{lineno}: {raw_line.strip()}")
    return findings


def _iter_repo_files() -> list[Path]:
    allowed_exts = PYTHON_EXTS | GO_EXTS | JS_TS_EXTS
    files: list[Path] = []
    for root_name in SCAN_ROOTS:
        base = ROOT / root_name
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".vite")
            )
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.suffix in allowed_exts:
                    files.append(path)
    return files


def test_2711_no_unguarded_process_group_kill_calls_outside_canonical_helpers() -> None:
    """Reject raw process-group kill calls outside canonical safe-kill helpers."""
    self_rel = Path(__file__).resolve().relative_to(ROOT).as_posix()
    violations: list[str] = []
    for path in _iter_repo_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in CANONICAL_HELPERS or rel == self_rel:
            continue
        text = path.read_text(encoding="utf-8", errors="surrogateescape")
        violations.extend(_scan_text(rel, text, path.suffix))

    assert violations == [], (
        "Unguarded process-group kill call(s) found outside canonical safe-kill "
        "helpers (use safe_killpg / SafeKillProcessGroup / safeKillProcessGroup):\n"
        + "\n".join(violations)
    )


def test_2711_canonical_safe_kill_helpers_enforce_pgid_gt_1() -> None:
    """Every allowlisted canonical helper must exist and enforce the > 1 guard."""
    for rel, required_tokens in CANONICAL_HELPERS.items():
        path = ROOT / rel
        assert path.is_file(), f"Missing canonical safe-kill helper: {rel}"
        text = path.read_text(encoding="utf-8")
        for token in required_tokens:
            assert token in text, (
                f"Canonical safe-kill helper {rel} is missing expected guard {token!r}"
            )
    # The embedded remote SSH supervisor must only call os.killpg inside its inline guard.
    ssh_text = (ROOT / "scripts/ci_certify_ssh.py").read_text(encoding="utf-8")
    ssh_hits = _scan_text("scripts/ci_certify_ssh.py", ssh_text, ".py")
    assert len(ssh_hits) == 1, (
        f"Expected exactly 1 guarded os.killpg in ci_certify_ssh.py: {ssh_hits}"
    )


def test_2711_static_guard_detects_all_forbidden_patterns() -> None:
    """Prove the static scanner catches Python, Go, and JS/TS broadkill patterns."""
    assert _scan_text("a.py", "os.killpg(pid, signal.SIGTERM)\n", ".py")
    assert _scan_text("a.py", "os.kill(-pid, signal.SIGKILL)\n", ".py")
    assert not _scan_text("a.py", "# os.killpg(pid, 15)\nos.kill(pid, 0)\n", ".py")

    assert _scan_text("a.go", "_ = syscall.Kill(-pid, syscall.SIGKILL)\n", ".go")
    assert _scan_text("a.go", "_ = unix.Kill(-pgid, unix.SIGTERM)\n", ".go")
    assert not _scan_text(
        "a.go", "// syscall.Kill(-pid, 9)\n_ = syscall.Kill(pid, 0)\n", ".go"
    )

    assert _scan_text("a.mjs", 'process.kill(-child.pid, "SIGTERM");\n', ".mjs")
    assert _scan_text("a.ts", "process.kill(-group, signal);\n", ".ts")
    assert not _scan_text(
        "a.mjs",
        '// process.kill(-pid, "SIGTERM")\nprocess.kill(process.pid, sig);\n',
        ".mjs",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group signalling")
def test_2711_script_safe_kill_rejects_invalid_and_forwards_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone scripts.safe_kill must raise ValueError for invalid PIDs/PGIDs."""
    killpg_calls: list[tuple[int, int]] = []
    kill_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig))
    )
    monkeypatch.setattr(os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))

    for bad in (MagicMock(), 1, 0, -1, -42, True, False, None, "123", 1.5):
        with pytest.raises(ValueError, match="Refusing to signal invalid"):
            script_safe_kill.safe_killpg(bad, signal.SIGTERM)
        with pytest.raises(ValueError, match="Refusing to signal invalid"):
            script_safe_kill.safe_kill_pid(bad, signal.SIGTERM)

    assert killpg_calls == []
    assert kill_calls == []

    assert script_safe_kill.safe_killpg(424242, signal.SIGTERM) is True
    assert script_safe_kill.safe_kill_pid(424243, signal.SIGKILL) is True
    assert killpg_calls == [(424242, signal.SIGTERM)]
    assert kill_calls == [(424243, signal.SIGKILL)]
