"""Every external tool starts through the shared launcher (#3066).

``process_registry.launch_program`` checks a tool's architecture on Windows
ARM64. ``run_command``, ``popen``, ``run_pipeline``, ``managed_process`` and
``run_captured`` all end there. A direct ``subprocess`` call skips the check, so
each one needs a reason in ``ALLOWED``.
"""

import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("src/wgsextract_cli", "gui/examples/WGSExtract/scripts")
LAUNCHER = "launch_program"

_SUBPROCESS = "run call check_call check_output getoutput getstatusoutput Popen"
_OS = (
    "system popen startfile posix_spawn posix_spawnp "
    "execl execle execlp execlpe execv execve execvp execvpe "
    "spawnl spawnle spawnlp spawnlpe spawnv spawnve spawnvp spawnvpe"
)
STARTERS = frozenset(
    {
        *(f"subprocess.{name}" for name in _SUBPROCESS.split()),
        *(f"os.{name}" for name in _OS.split()),
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
        "asyncio.subprocess.create_subprocess_exec",
        "asyncio.subprocess.create_subprocess_shell",
        "psutil.Popen",
        "pty.spawn",
        # Our Popen subclass: a factory for the launcher, never called directly.
        "wgsextract_cli.core._managed_popen.ManagedPopen",
    }
)
_MODULES = frozenset(name.rpartition(".")[0] for name in STARTERS)

_OWN_PYTHON = "our own interpreter, checked at startup"
_MACOS = "a macOS system tool, never started on Windows"
# (file, function): (uses, why they may skip the launcher)
ALLOWED: dict[tuple[str, str], tuple[int, str]] = {
    ("src/wgsextract_cli/core/_windows_job.py", "_inherited_limits"): (1, _OWN_PYTHON),
    ("src/wgsextract_cli/core/cancellable_http.py", "_resolve"): (1, _OWN_PYTHON),
    ("src/wgsextract_cli/core/issue_report/environment.py", "_cpu_model"): (1, _MACOS),
    ("src/wgsextract_cli/core/issue_report/environment.py", "_git_short_sha"): (
        1,
        "git, only to describe a source checkout",
    ),
    ("src/wgsextract_cli/core/process_registry.py", "<module>"): (
        1,
        "keeps the Popen class for poll(); starts nothing",
    ),
    ("src/wgsextract_cli/core/process_registry.py", "ProcessRegistry._spawn"): (
        1,
        "the default factory it hands to the launcher",
    ),
    (
        "src/wgsextract_cli/core/process_registry.py",
        "_terminate_unowned_windows_trees",
    ): (1, "Windows' taskkill; stopping a tool can't depend on a check"),
    ("src/wgsextract_cli/core/runtime.py", "_sysctl_output"): (1, _MACOS),
    ("src/wgsextract_cli/core/storage_placement.py", "_mount_types"): (1, _MACOS),
    ("src/wgsextract_cli/core/utils.py", "popen"): (
        1,
        "the factory it hands to the launcher",
    ),
    ("gui/examples/WGSExtract/scripts/installed_cli.py", "launch"): (
        2,
        "starts the CLI's own environment, before its package can be imported",
    ),
}


def _imported_names(tree: ast.AST) -> dict[str, str]:
    """What each imported name stands for, wherever the file imports it."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    names[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node: ast.expr, names: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return names.get(node.id, "")
    if isinstance(node, ast.Attribute) and (owner := _dotted(node.value, names)):
        return f"{owner}.{node.attr}"
    return ""


def _is_named(function: ast.expr, name: str) -> bool:
    return (isinstance(function, ast.Name) and function.id == name) or (
        isinstance(function, ast.Attribute) and function.attr == name
    )


def direct_launches(source: str) -> Iterator[tuple[str, int]]:
    """Yield (function, line) for each process starter used outside the launcher.

    Any use counts, not only a call, as an alias or a callback can start a tool
    too. Types don't count: annotations, base classes, isinstance(), Popen[bytes].
    """
    tree = ast.parse(source)
    names = _imported_names(tree)

    def visit(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[str, int]]:
        if isinstance(node, (ast.Name, ast.Attribute)) and (
            _dotted(node, names) in STARTERS
        ):
            yield ".".join(scope) or "<module>", node.lineno
            return
        skipped: list[ast.AST | None] = []
        inner = scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inner = (*scope, node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            skipped.append(node.returns)
        elif isinstance(node, (ast.arg, ast.AnnAssign)):
            skipped.append(node.annotation)
        elif isinstance(node, ast.ClassDef):
            skipped.extend(node.bases)
        elif isinstance(node, ast.Subscript):
            if _dotted(node.value, names) in STARTERS:
                skipped.append(node.value)
        elif isinstance(node, ast.Call):
            if _is_named(node.func, LAUNCHER):
                skipped.extend(node.args[:1])
            elif _is_named(node.func, "isinstance"):
                skipped.extend(node.args[1:])
            elif isinstance(node.func, ast.Subscript):
                # subprocess.Popen[bytes](...) starts a process
                yield from visit(node.func.value, scope)
        for child in ast.iter_child_nodes(node):
            if child not in skipped:
                yield from visit(child, inner)

    yield from visit(tree, ())


def test_3066_external_tools_start_through_the_shared_launcher() -> None:
    found: Counter[tuple[str, str]] = Counter()
    lines: list[str] = []
    for root in SCAN_ROOTS:
        for path in sorted((ROOT / root).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if not any(module.split(".")[-1] in source for module in _MODULES):
                continue
            name = path.relative_to(ROOT).as_posix()
            for function, line in direct_launches(source):
                found[name, function] += 1
                if (name, function) not in ALLOWED:
                    lines.append(f"{name}:{line} in {function}")
    assert not lines, (
        "Start external tools with core.utils.run_command, popen or run_pipeline, "
        "or process_registry.managed_process, run_captured or launch_program, so "
        "Windows ARM64 checks them first. If this never starts an external tool, "
        "add it to ALLOWED with the reason:\n" + "\n".join(lines)
    )
    assert found == {site: uses for site, (uses, _reason) in ALLOWED.items()}


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\ndef f(): subprocess.run(['samtools'])",
        "import subprocess as sp\ndef f(): sp.check_output(['samtools'])",
        "from subprocess import Popen as P\ndef f(): P(['samtools'])",
        "def f():\n import subprocess\n subprocess.Popen[bytes](['samtools'])",
        "import subprocess\ndef f(): start = subprocess.call; start(['samtools'])",
        "import subprocess\ndef f(): subprocess.run(['samtools']).args[0]",
        "import subprocess\ndef f(): retry(subprocess.run, ['samtools'])",
        "import subprocess\ndef f(): launch_program(g, subprocess.run(['samtools']))",
        "import os\ndef f(): os.system('samtools')",
        "import asyncio\nasync def f(): asyncio.create_subprocess_exec('samtools')",
        "from wgsextract_cli.core._managed_popen import ManagedPopen\n"
        "def f(): ManagedPopen(['samtools'])",
    ],
)
def test_3066_guard_finds_direct_launches(source: str) -> None:
    assert [function for function, _line in direct_launches(source)] == ["f"]


def test_3066_guard_accepts_the_launcher_and_types() -> None:
    source = """
import subprocess
from wgsextract_cli.core import process_registry
class Child(subprocess.Popen[bytes]): ...
def f(process: subprocess.Popen, other: subprocess.Popen[bytes]) -> subprocess.Popen:
    kept: list[subprocess.Popen[bytes]] = []
    assert isinstance(process, subprocess.Popen)
    process_registry.launch_program(subprocess.run, ["samtools"], stdin=subprocess.PIPE)
    return launch_program(subprocess.Popen, ["samtools"])
"""
    assert list(direct_launches(source)) == []
