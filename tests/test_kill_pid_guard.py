"""Repo-wide static guard against unguarded process/group kills (#2711).

Calling ``os.killpg(1, sig)`` or ``kill(-1, sig)`` signals every process owned
by the current user (wiping out ``systemd --user`` on Linux); ``killpg(0, sig)``
or JS ``process.kill(-undefined, sig)`` (``NaN -> 0``) signals our own process
group; and 64-bit integers above ``0x7fffffff`` can narrow to ``-1`` in 32-bit
``pid_t``. Every non-self signal across Python, Go, and JS/TS must go through
the canonical safe-kill helpers enforcing ``2 <= pid <= 0x7fffffff``.
"""

from __future__ import annotations

import ast
import os
import re
import signal
import sys
import unicodedata
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPOSITORY_GUARD = True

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

_GO_KILL_CALL = re.compile(r"\b(?:syscall|unix)\s*\.\s*Kill\s*\(")
_JS_KILL_CALL = re.compile(r"\bprocess\s*\.\s*kill\s*\(")
_PY_OS_TOKEN = re.compile(r"\bos\b")
_PY_KILL_TOKEN = re.compile(r"\bkill(?:pg)?\b")
_C_COMMENT_OR_STRING = re.compile(
    r"//[^\n]*|/\*[\s\S]*?(?:\*/|$)|\"(?:\\[\s\S]|[^\"\\])*\"?|'(?:\\[\s\S]|[^'\\])*'?|`[^`]*`?"
)

# Canonical safe-kill helper files and the required bound-check tokens they must keep.
CANONICAL_HELPERS: dict[str, tuple[str, ...]] = {
    "src/wgsextract_cli/core/process_registry.py": (
        "def safe_killpg(",
        "def safe_kill_pid(",
        "_MAX_POSIX_PID = 0x7FFFFFFF",
        "type(value) is int and 1 < value <= _MAX_POSIX_PID",
    ),
    "scripts/safe_kill.py": (
        "def safe_killpg(",
        "def safe_kill_pid(",
        "_MAX_POSIX_PID = 0x7FFFFFFF",
        "type(value) is int and 1 < value <= _MAX_POSIX_PID",
    ),
    "scripts/ci_certify_ssh.py": (
        "def safe_killpg(pgid, sig):",
        "type(pgid) is not int or pgid <= 1 or pgid > 0x7FFFFFFF",
    ),
    "daemon/internal/runner/proctree_unix.go": (
        "func SafeKillProcessGroup(",
        "func SafeKillPID(",
        "pgid <= 1 || pgid > math.MaxInt32",
        "pid <= 1 || pid > math.MaxInt32",
    ),
    "gui/next/tests/vite-cache.mjs": (
        "export function safeKillProcessGroup(",
        "const MAX_POSIX_PID = 0x7fffffff;",
        "!Number.isInteger(pid) || pid <= 1 || pid > MAX_POSIX_PID",
    ),
    "gui/app/scripts/viewer-process-groups.mjs": (
        "export function safeKillProcessGroup(",
        "const MAX_POSIX_PID = 0x7fffffff;",
        "!Number.isInteger(group) || group <= 1 || group > MAX_POSIX_PID",
    ),
}

# Exact Python functions permitted to call os.killpg / os.kill directly.
_ALLOWED_PY_FUNCTIONS: dict[str, frozenset[str]] = {
    "src/wgsextract_cli/core/process_registry.py": frozenset(
        {"safe_killpg", "safe_kill_pid"}
    ),
    "scripts/safe_kill.py": frozenset({"safe_killpg", "safe_kill_pid"}),
}


def _blank_preserving_newlines(match: re.Match[str]) -> str:
    token = match.group(0)
    if token[0] in ('"', "'", "`"):
        quote = token[0]
        if quote == "`":
            closed = len(token) >= 2 and token[-1] == quote
        else:
            backslashes = 0
            idx = len(token) - 2
            while idx >= 1 and token[idx] == "\\":
                backslashes += 1
                idx -= 1
            closed = len(token) >= 2 and token[-1] == quote and backslashes % 2 == 0
        inner = token[1:-1] if closed else token[1:]
        blanked = re.sub(r"[^\n]", " ", inner)
        return f"{quote}{blanked}{quote}" if closed else f"{quote}{blanked}"
    return re.sub(r"[^\n]", " ", token)


def _strip_c_comments(text: str) -> str:
    """Replace // line comments, /* ... */ block comments, and string contents with spaces."""
    return _C_COMMENT_OR_STRING.sub(_blank_preserving_newlines, text)


def _split_call_args(source: str, open_paren_index: int) -> list[str]:
    """Extract top-level comma-separated argument slices starting after ``(``."""
    args: list[str] = []
    depth = 1
    start = open_paren_index + 1
    i = start
    n = len(source)
    while i < n and depth > 0:
        ch = source[i]
        if ch in ('"', "'", "`"):
            quote = ch
            i += 1
            while i < n:
                c = source[i]
                i += 1
                if c == "\\" and quote != "`" and i < n:
                    i += 1
                elif c == quote:
                    break
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append(source[start:i].strip())
                break
        elif ch == "," and depth == 1:
            args.append(source[start:i].strip())
            start = i + 1
        i += 1
    return args


def _scan_c_like(rel_path: str, text: str, ext: str) -> list[str]:
    cleaned = _strip_c_comments(text)
    pattern = _GO_KILL_CALL if ext in GO_EXTS else _JS_KILL_CALL
    findings: list[str] = []
    for match in pattern.finditer(cleaned):
        lineno = cleaned.count("\n", 0, match.start()) + 1
        args = _split_call_args(cleaned, match.end() - 1)
        target = args[0] if args else ""
        sig = args[1] if len(args) > 1 else ""
        # Harmless liveness probes (sig == 0 with non-negative target) are permitted.
        if sig == "0" and not target.startswith("-"):
            continue
        # Self-signal re-raise in JS runners is permitted.
        if ext in JS_TS_EXTS and target == "process.pid":
            continue
        snippet = " ".join(match.group(0).split())
        findings.append(f"{rel_path}:{lineno}: {snippet}{', '.join(args)})")
    return findings


def _is_zero_literal(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Constant) and type(node.value) is int and node.value == 0
    )


def _is_self_or_parent_pid(node: ast.AST | None, os_aliases: set[str]) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in os_aliases
        and node.func.attr in {"getpid", "getppid"}
        and not node.args
        and not node.keywords
    )


def _is_negative_expr(node: ast.AST | None, negated_names: set[str]) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return True
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value <= 0:
        return True
    if isinstance(node, ast.Name) and node.id in negated_names:
        return True
    return False


def _is_unvalidated_int_call(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "int"
    )


def _scan_python_ast(
    rel_path: str,
    text: str,
    *,
    strict_kill: bool,
    allowed_functions: frozenset[str] = frozenset(),
) -> list[str]:
    """Scan Python AST for raw killpg/kill calls, including aliases and multiline calls."""
    tree = ast.parse(text, filename=rel_path)
    os_aliases: set[str] = set()
    killpg_aliases: set[str] = set()
    kill_aliases: set[str] = set()
    assignments: list[tuple[list[ast.AST], ast.AST]] = []
    calls: list[tuple[ast.Call, str | None]] = []

    if allowed_functions:

        def collect(node: ast.AST, enclosing_fn: str | None) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                enclosing_fn = node.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "os":
                        os_aliases.add(alias.asname or "os")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name == "killpg":
                        killpg_aliases.add(local)
                    elif alias.name == "kill":
                        kill_aliases.add(local)
            elif isinstance(node, ast.Assign):
                assignments.append((node.targets, node.value))
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                assignments.append(([node.target], node.value))
            elif isinstance(node, ast.Call):
                calls.append((node, enclosing_fn))
            for child in ast.iter_child_nodes(node):
                collect(child, enclosing_fn)

        collect(tree, None)
    else:
        for node in ast.walk(tree):
            node_type = type(node)
            if node_type is ast.Call:
                calls.append((node, None))
            elif node_type is ast.Assign:
                assignments.append((node.targets, node.value))
            elif node_type is ast.Import:
                for alias in node.names:
                    if alias.name == "os":
                        os_aliases.add(alias.asname or "os")
            elif node_type is ast.ImportFrom:
                if node.module == "os":
                    for alias in node.names:
                        local = alias.asname or alias.name
                        if alias.name == "killpg":
                            killpg_aliases.add(local)
                        elif alias.name == "kill":
                            kill_aliases.add(local)
            elif node_type is ast.AnnAssign and node.value is not None:
                assignments.append(([node.target], node.value))
    if not (os_aliases or killpg_aliases or kill_aliases):
        return []

    # Track aliases bound via assign (send = os.kill / send = os.killpg / getattr)
    # and unary-negated vars to a fixed point so chained aliases are also caught.
    negated_names: set[str] = set()

    def _alias_kind(value: ast.AST) -> str | None:
        if (
            isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and value.value.id in os_aliases
            and value.attr in {"killpg", "kill"}
        ):
            return value.attr
        if isinstance(value, ast.Name):
            if value.id in killpg_aliases:
                return "killpg"
            if value.id in kill_aliases:
                return "kill"
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "getattr"
            and len(value.args) >= 2
            and isinstance(value.args[0], ast.Name)
            and value.args[0].id in os_aliases
            and isinstance(value.args[1], ast.Constant)
            and value.args[1].value in {"killpg", "kill"}
        ):
            return str(value.args[1].value)
        return None

    changed = True
    while changed:
        changed = False
        for targets, value in assignments:
            is_neg = _is_negative_expr(value, negated_names)
            kind = _alias_kind(value)
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if is_neg and target.id not in negated_names:
                    negated_names.add(target.id)
                    changed = True
                if kind == "killpg" and target.id not in killpg_aliases:
                    killpg_aliases.add(target.id)
                    changed = True
                elif kind == "kill" and target.id not in kill_aliases:
                    kill_aliases.add(target.id)
                    changed = True

    findings: list[str] = []
    for node, enclosing_fn in calls:
        if enclosing_fn in allowed_functions:
            continue
        func = node.func
        call_kind: str | None = None
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in os_aliases
            and func.attr in {"killpg", "kill"}
        ):
            call_kind = func.attr
        elif isinstance(func, ast.Name):
            if func.id in killpg_aliases:
                call_kind = "killpg"
            elif func.id in kill_aliases:
                call_kind = "kill"

        if call_kind == "killpg":
            findings.append(f"{rel_path}:{node.lineno}: {ast.unparse(node)}")
        elif call_kind == "kill":
            target = node.args[0] if node.args else None
            sig = node.args[1] if len(node.args) > 1 else None
            is_probe = _is_zero_literal(sig) and not _is_negative_expr(
                target, negated_names
            )
            is_self = _is_self_or_parent_pid(target, os_aliases)
            if not is_probe and not is_self:
                if (
                    strict_kill
                    or _is_negative_expr(target, negated_names)
                    or _is_unvalidated_int_call(target)
                ):
                    findings.append(f"{rel_path}:{node.lineno}: {ast.unparse(node)}")
    return findings


def _scan_text(rel_path: str, text: str, ext: str) -> list[str]:
    if ext in PYTHON_EXTS:
        norm = text if text.isascii() else unicodedata.normalize("NFKC", text)
        if "kill" not in norm or "os" not in norm:
            return []
        if not (_PY_OS_TOKEN.search(norm) and _PY_KILL_TOKEN.search(norm)):
            return []
        allowed = _ALLOWED_PY_FUNCTIONS.get(rel_path, frozenset())
        return _scan_python_ast(
            rel_path, text, strict_kill=True, allowed_functions=allowed
        )
    if ext in GO_EXTS:
        if "Kill" not in text or ("syscall" not in text and "unix" not in text):
            return []
        return _scan_c_like(rel_path, text, ext)
    if ext in JS_TS_EXTS:
        if "kill" not in text or "process" not in text:
            return []
        return _scan_c_like(rel_path, text, ext)
    return []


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
    """Reject raw process/group kill calls outside canonical safe-kill helpers."""
    self_rel = Path(__file__).resolve().relative_to(ROOT).as_posix()
    violations: list[str] = []
    for path in _iter_repo_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel == self_rel:
            continue
        if rel in CANONICAL_HELPERS and path.suffix not in PYTHON_EXTS:
            continue
        text = path.read_text(encoding="utf-8", errors="surrogateescape")
        violations.extend(_scan_text(rel, text, path.suffix))

    assert violations == [], (
        "Unguarded kill call(s) found outside canonical safe-kill helpers "
        "(use safe_killpg / safe_kill_pid / SafeKillProcessGroup / SafeKillPID / "
        "safeKillProcessGroup):\n" + "\n".join(violations)
    )


def test_2711_canonical_safe_kill_helpers_enforce_bounds() -> None:
    """Every canonical helper must exist, enforce 2..0x7fffffff, and contain only its guarded call."""
    for rel, required_tokens in CANONICAL_HELPERS.items():
        path = ROOT / rel
        assert path.is_file(), f"Missing canonical safe-kill helper: {rel}"
        text = path.read_text(encoding="utf-8")
        for token in required_tokens:
            assert token in text, (
                f"Canonical safe-kill helper {rel} is missing expected guard {token!r}"
            )

    # Embedded remote SSH supervisor must only call os.killpg inside its inline safe_killpg.
    from scripts.ci_certify_ssh import SUPERVISOR

    ssh_violations = _scan_python_ast(
        "scripts/ci_certify_ssh.py::SUPERVISOR",
        SUPERVISOR,
        strict_kill=True,
        allowed_functions=frozenset({"safe_killpg"}),
    )
    assert ssh_violations == [], (
        f"Unexpected kill calls in remote SUPERVISOR script: {ssh_violations}"
    )

    # Embedded standalone test-fake scripts must only call os.kill inside their inline safe_kill_pid.
    from tests.fakes.deepvariant import _DV_COMMON
    from tests.fakes.docker import _FAKE_DOCKER

    for label, body in (
        ("tests/fakes/docker.py::_FAKE_DOCKER", _FAKE_DOCKER),
        ("tests/fakes/deepvariant.py::_DV_COMMON", _DV_COMMON),
    ):
        assert "pid <= 1 or pid > 0x7FFFFFFF" in body, (
            f"{label} missing safe_kill_pid bounds"
        )
        fake_violations = _scan_python_ast(
            label,
            body,
            strict_kill=True,
            allowed_functions=frozenset({"safe_kill_pid"}),
        )
        assert fake_violations == [], (
            f"Unexpected kill calls in embedded fake script {label}: {fake_violations}"
        )

    # JS canonical helpers must each have exactly one non-probe process.kill call.
    for js_rel in (
        "gui/next/tests/vite-cache.mjs",
        "gui/app/scripts/viewer-process-groups.mjs",
    ):
        hits = _scan_c_like(js_rel, (ROOT / js_rel).read_text(encoding="utf-8"), ".mjs")
        assert len(hits) == 1, (
            f"Expected exactly 1 guarded process.kill in {js_rel}: {hits}"
        )


def test_2711_gui_only_diff_selects_kill_pid_repository_guard() -> None:
    """A GUI-only diff must select this REPOSITORY_GUARD test module."""
    from scripts.ci_test_dependencies import docs_test_targets

    selected = docs_test_targets(["gui/next/tests/preview.mjs"])
    assert "tests/test_kill_pid_guard.py" in selected


def test_2711_static_guard_detects_multiline_aliases_and_variable_pids() -> None:
    """Prove the static scanner catches multiline, aliased, and variable-PID kills with zero false positives."""
    # Python: multiline, aliases, variable-PID negative kill, unvalidated int(), docstrings & comments.
    assert _scan_text(
        "src/a.py", "import os\nos.killpg(\n    pid,\n    signal.SIGTERM,\n)\n", ".py"
    )
    assert _scan_text("src/a.py", "from os import killpg as kpg\nkpg(pid, 15)\n", ".py")
    assert _scan_text(
        "src/a.py", "import os as _os\n_os.kill(\n    -pid,\n    15,\n)\n", ".py"
    )
    assert _scan_text(
        "tests/a.py", "from os import kill as k\ntarget = -pid\nk(target, 15)\n", ".py"
    )
    assert _scan_text("tests/a.py", "import os\nos.kill(int(raw), 9)\n", ".py")
    assert _scan_text("tests/a.py", "import os\nos.kill(target_pid, 15)\n", ".py")
    assert _scan_text("src/a.py", "import os\nos.kill(target_pid, 15)\n", ".py")
    assert _scan_text(
        "tests/a.py", "import os\nsend = os.kill\nsend(target_pid, 15)\n", ".py"
    )
    assert _scan_text(
        "src/a.py",
        "import os\nsend = os.killpg\nforward = send\nforward(pgid, 9)\n",
        ".py",
    )
    assert not _scan_text(
        "src/a.py",
        '"""Never call os.killpg(pid, 15) or os.kill(-pid, 9)."""\n'
        "import os\n"
        "# os.killpg(pid, 15)\n"
        "os.kill(pid, 0)\n"
        "os.kill(os.getpid(), 15)\n",
        ".py",
    )

    # Go: multiline, variable PIDs, block & line comments.
    assert _scan_text(
        "daemon/a.go", "_ = syscall.Kill(\n\t-pid,\n\tsyscall.SIGKILL,\n)\n", ".go"
    )
    assert _scan_text("daemon/a.go", "_ = unix.Kill(negPID, unix.SIGTERM)\n", ".go")
    assert not _scan_text(
        "daemon/a.go",
        "/* syscall.Kill(-pid, syscall.SIGKILL) */\n"
        "// unix.Kill(-pgid, unix.SIGTERM)\n"
        "_ = syscall.Kill(pid, 0)\n",
        ".go",
    )

    # JS/TS: multiline, variable PIDs, comments & self-signal.
    assert _scan_text(
        "gui/a.mjs", 'process.kill(\n  -child.pid,\n  "SIGTERM"\n);\n', ".mjs"
    )
    assert _scan_text("gui/a.ts", 'process.kill(target, "SIGKILL");\n', ".ts")
    assert not _scan_text(
        "gui/a.mjs",
        '/* process.kill(-pid, "SIGKILL") */\n'
        '// process.kill(-pid, "SIGTERM")\n'
        'test("never calls process.kill(-pid, 9)", () => {});\n'
        "process.kill(pid, 0);\n"
        "process.kill(process.pid, sig);\n",
        ".mjs",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group signalling")
def test_2711_script_safe_kill_rejects_invalid_and_forwards_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone scripts.safe_kill must raise ValueError for invalid PIDs/PGIDs."""
    from scripts import safe_kill as script_safe_kill

    killpg_calls: list[tuple[int, int]] = []
    kill_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig))
    )
    monkeypatch.setattr(os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))

    for bad in (
        MagicMock(),
        1,
        0,
        -1,
        -42,
        True,
        False,
        None,
        "123",
        1.5,
        0x80000000,
        0xFFFFFFFF,
        0x100000001,
    ):
        with pytest.raises(ValueError, match="Refusing to signal invalid"):
            script_safe_kill.safe_killpg(bad, signal.SIGTERM)
        with pytest.raises(ValueError, match="Refusing to signal invalid"):
            script_safe_kill.safe_kill_pid(bad, signal.SIGTERM)

    assert killpg_calls == []
    assert kill_calls == []

    assert script_safe_kill.safe_killpg(424242, signal.SIGTERM) is True
    assert script_safe_kill.safe_kill_pid(0x7FFFFFFF, signal.SIGKILL) is True
    assert killpg_calls == [(424242, signal.SIGTERM)]
    assert kill_calls == [(0x7FFFFFFF, signal.SIGKILL)]
