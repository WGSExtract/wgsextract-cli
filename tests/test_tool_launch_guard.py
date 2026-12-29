"""Every external tool starts through the shared launcher (#3066).

``process_registry.launch_program`` checks a tool's architecture on Windows
ARM64. ``run_command``, ``popen``, ``run_pipeline``, ``managed_process`` and
``run_captured`` all end there. A direct ``subprocess`` call skips the check, so
each one needs a reason in ``ALLOWED``.
"""

import ast
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("src/wgsextract_cli", "gui/examples/WGSExtract/scripts")
LAUNCHER = "launch_program"
# These pass ``executable=`` on to the launcher.
TAKES_EXECUTABLE = {LAUNCHER, "spawn", "managed_process", "run_captured_pipes"}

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
        "_managed_popen.ManagedPopen",
    }
)
_STARTER_ENDINGS = tuple(f".{name}" for name in STARTERS)
_STARTER_NAMES = frozenset(name.rpartition(".")[2] for name in STARTERS)

_OWN_PYTHON = "our own interpreter, checked at startup"
_CHECKED = "the image the ARM64 check returned"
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
    ("src/wgsextract_cli/core/process_registry.py", "launch_program"): (
        1,
        "the launcher itself",
    ),
    ("src/wgsextract_cli/core/process_registry.py", "run_captured_pipes"): (
        1,
        _CHECKED,
    ),
    ("src/wgsextract_cli/core/dependency_checks.py", "_run_probe"): (1, _CHECKED),
    ("src/wgsextract_cli/core/utils.py", "run_command"): (1, _CHECKED),
    ("src/wgsextract_cli/core/utils.py", "popen"): (
        2,
        f"the factory it hands to the launcher, and {_CHECKED}",
    ),
    ("gui/examples/WGSExtract/scripts/viewer_region.py", "launch_program"): (
        1,
        "for an older CLI; refuses to start anything on Windows ARM64",
    ),
    ("gui/examples/WGSExtract/scripts/installed_cli.py", "launch"): (
        2,
        "starts the CLI's own environment, before its package can be imported",
    ),
}


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_SCOPES = (*_FUNCTIONS, ast.ClassDef)
_ASSIGNMENTS = (ast.Assign, ast.AnnAssign, ast.NamedExpr)
_BINDINGS = (*_ASSIGNMENTS, ast.Import, ast.ImportFrom, *_SCOPES, ast.Name)
_LOCAL_LAUNCHER = f"<local>.{LAUNCHER}"


class _Scope:
    """What each name can stand for in one function, class or module.

    A name keeps every value it is given, in any order: a possible launch counts.
    """

    def __init__(self, node: ast.AST, parent: "_Scope | None" = None) -> None:
        self.is_class = isinstance(node, ast.ClassDef)
        self.parent = parent
        self.values: dict[str, list[str | tuple[ast.expr, _Scope]]] = {}
        self.outer: dict[str, _Scope] = {}
        if isinstance(node, _FUNCTIONS):
            for arg in ast.walk(node.args):
                if isinstance(arg, ast.arg):
                    self._bind(arg.arg, "")
        body = node.body if isinstance(node, (ast.Module, *_SCOPES)) else []
        bindings = []
        for child in _own_nodes(body if isinstance(body, list) else [body]):
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                self._bind_outside(child)
            elif isinstance(child, _BINDINGS):
                bindings.append(child)
        for child in bindings:
            self._read(child)

    def _bind_outside(self, node: ast.Global | ast.Nonlocal) -> None:
        for name in node.names:
            owner = self.parent
            while owner and owner.parent:
                if isinstance(node, ast.Nonlocal) and name in owner.values:
                    break
                owner = owner.parent
            if owner:
                self.outer[name] = owner

    def _bind(self, name: str, value: "str | tuple[ast.expr, _Scope]") -> None:
        self.outer.get(name, self).values.setdefault(name, []).append(value)

    def _read(self, node: ast.AST) -> None:
        if isinstance(node, _ASSIGNMENTS):
            for name, value in _aliases(node):
                self._bind(name, (value, self))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                self._bind(alias.asname or top, alias.name if alias.asname else top)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                module = "." * node.level + (node.module or "")
                self._bind(alias.asname or alias.name, f"{module}.{alias.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._bind(node.name, f"<local>.{node.name}")
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            self._bind(node.id, "")

    def lookup(self, name: str) -> "list[str | tuple[ast.expr, _Scope]] | None":
        """What ``name`` can be here; None when nothing binds it (a builtin)."""
        scope: _Scope | None = self.outer.get(name, self)
        while scope:
            if name in scope.values:
                return scope.values[name]
            scope = scope.parent
            while scope and scope.is_class:
                scope = scope.parent
        return None


def _own_nodes(body: Sequence[ast.AST]) -> Iterator[ast.AST]:
    """The nodes of a scope, without the insides of the scopes within it."""
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _SCOPES):
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _aliases(node: ast.AST) -> Iterator[tuple[str, ast.expr]]:
    """(name, value) for each plain assignment: ``sp = subprocess``."""
    if isinstance(node, ast.Assign):
        targets, value = node.targets, node.value
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value:
        targets, value = [node.target], node.value
    else:
        return
    for target in targets:
        if isinstance(target, ast.Name):
            yield target.id, value


def _meanings(
    node: ast.expr, scope: _Scope, seen: frozenset[int] = frozenset()
) -> set[str]:
    """Every dotted name an expression can stand for, "" for anything else."""
    if isinstance(node, ast.NamedExpr):
        return _meanings(node.value, scope, seen)
    if isinstance(node, ast.Name):
        values = scope.lookup(node.id)
        if values is None:
            return {node.id}
        if id(values) in seen:
            return set()
        found: set[str] = set()
        for value in values:
            if isinstance(value, str):
                found.add(value)
            else:
                found |= _meanings(*value, seen | {id(values)})
        return found
    if isinstance(node, ast.Attribute):
        return {f"{name}.{node.attr}" for name in _meanings(node.value, scope, seen)}
    if isinstance(node, ast.Subscript):  # Popen[bytes]
        return _meanings(node.value, scope, seen) & STARTERS
    if isinstance(node, ast.Call):
        return _call_value(node, scope, _meanings(node.func, scope, seen), seen)
    return {""}


def _call_value(
    node: ast.Call, scope: _Scope, called: set[str], seen: frozenset[int] = frozenset()
) -> set[str]:
    if called == {"getattr"} or called & {"__import__", "importlib.import_module"}:
        text = next(
            (
                arg.value
                for arg in node.args[:2]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ),
            None,
        )
        if text is not None:
            if called == {"getattr"}:
                return {
                    f"{name}.{text}" for name in _meanings(node.args[0], scope, seen)
                }
            return {text}
    return {""}


def _starts_a_process(names: set[str]) -> bool:
    return any(
        name.rpartition(".")[2] in _STARTER_NAMES
        and (name in STARTERS or name.endswith(_STARTER_ENDINGS))
        for name in names
    )


def _is_subprocess_module(names: set[str]) -> bool:
    return any(name == "subprocess" or name.endswith(".subprocess") for name in names)


def _is_launcher(names: set[str]) -> bool:
    """Whether a call can only reach the shared launcher (or a listed stand-in)."""
    return bool(names) and all(
        name == _LOCAL_LAUNCHER or name.endswith(f".process_registry.{LAUNCHER}")
        for name in names
    )


def _plain_reference(node: ast.expr) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name)


def _parts_outside(node: ast.AST) -> list[ast.expr]:
    """What a function or class evaluates in the scope around it, except types."""
    parts: list[ast.expr | None] = []
    if isinstance(node, _FUNCTIONS):
        parts += [*node.args.defaults, *node.args.kw_defaults]
    if isinstance(node, ast.ClassDef):
        parts.extend(base for base in node.bases if not _plain_reference(base))
        parts.extend(keyword.value for keyword in node.keywords)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        parts += node.decorator_list
    return [part for part in parts if part]


def direct_launches(source: str) -> Iterator[tuple[str, int]]:
    """Yield (function, line) for each launch the shared launcher may not check:

    - a process starter used in any way outside the launcher, as an alias or a
      callback can start a tool too;
    - the ``subprocess`` module handed to other code;
    - another function named like the launcher;
    - ``executable=`` for a launcher, which names another program than argv does.

    Types don't count: annotations, base classes, isinstance(), Popen[bytes].
    """
    tree = ast.parse(source)
    findings: list[tuple[str, int]] = []

    def report(path: tuple[str, ...], line: int) -> None:
        findings.append((".".join(path) or "<module>", line))

    def visit(node: ast.AST, scope: _Scope, path: tuple[str, ...]) -> None:
        if isinstance(node, _SCOPES):
            name = () if isinstance(node, ast.Lambda) else (node.name,)
            if name == (LAUNCHER,):
                report((*path, LAUNCHER), node.lineno)
            for part in _parts_outside(node):
                visit(part, scope, path)
            inner = _Scope(node, scope)
            nested = (*path, *name)
            for child in node.body if isinstance(node.body, list) else [node.body]:
                visit(child, inner, nested)
            return
        if isinstance(node, (ast.Name, ast.Attribute)):
            if isinstance(node.ctx, ast.Load):
                names = _meanings(node, scope)
                if _starts_a_process(names) or _is_subprocess_module(names):
                    report(path, node.lineno)
                    return
            # subprocess.PIPE uses the module, but starts nothing.
            base: ast.expr = node
            while isinstance(base, ast.Attribute):
                base = base.value
            if not isinstance(base, ast.Name):
                visit(base, scope, path)
            return
        skipped: list[ast.AST] = []
        if isinstance(node, ast.AnnAssign):
            skipped.append(node.annotation)
        elif isinstance(node, ast.Subscript):
            if _starts_a_process(_meanings(node.value, scope)):
                skipped.append(node.value)
        elif isinstance(node, ast.Call):
            called = _meanings(node.func, scope)
            if _is_launcher(called) and node.args and _plain_reference(node.args[0]):
                skipped.append(node.args[0])
            elif called == {"isinstance"}:
                skipped += node.args[1:]
            elif called == {"getattr"}:
                skipped += node.args[:1]
            if _starts_a_process(_call_value(node, scope, called)) or (
                isinstance(node.func, ast.Subscript) and _starts_a_process(called)
            ):
                report(path, node.lineno)
            if any(key.arg == "executable" for key in node.keywords) and any(
                name.rpartition(".")[2] in TAKES_EXECUTABLE for name in called
            ):
                report(path, node.lineno)
        if not scope.is_class and isinstance(node, _ASSIGNMENTS):
            for _name, value in _aliases(node):
                if _is_subprocess_module(_meanings(value, scope)):
                    skipped.append(value)
        for child in ast.iter_child_nodes(node):
            if child not in skipped:
                visit(child, scope, path)

    visit(tree, _Scope(tree), ())
    return iter(findings)


def _check_repository(root: Path) -> None:
    found: Counter[tuple[str, str]] = Counter()
    lines: list[str] = []
    for directory in SCAN_ROOTS:
        for path in sorted((root / directory).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            name = path.relative_to(root).as_posix()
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


def test_3066_external_tools_start_through_the_shared_launcher() -> None:
    _check_repository(ROOT)


@pytest.mark.parametrize(
    "body",
    [
        "subprocess.run(cmd)",
        "subprocess.Popen[bytes](cmd)",
        "subprocess.run(cmd).args[0]",
        "retry(subprocess.run, cmd)",
        "start = subprocess.call; start(cmd)",
        "sp = subprocess; sp.run(cmd)",
        "sp = again = subprocess; again.run(cmd)",
        "sp, count = subprocess, 1; sp.run(cmd)",
        "(sp := subprocess).run(cmd)",
        "first = subprocess; second = first; second.run(cmd)",
        "Child = subprocess.Popen[bytes]; Child(cmd)",
        "getattr(subprocess, 'run')(cmd)",
        "tools.subprocess.run(cmd)",
        "helper(subprocess)",
        "self.sp = subprocess",
        "import subprocess as sp; sp.check_output(cmd)",
        "from subprocess import Popen as P; P(cmd)",
        "from wgsextract_cli.core._managed_popen import ManagedPopen as M; M(cmd)",
        "from ._managed_popen import ManagedPopen; ManagedPopen(cmd)",
        "import os as system; system.system(cmd)",
        "import asyncio; asyncio.create_subprocess_exec(cmd)",
        "import importlib; importlib.import_module('subprocess').run(cmd)",
        "launch_program(callback, subprocess.run(cmd))",
        "launch_program(make_factory(subprocess.run(cmd)), cmd)",
        "other.launch_program(subprocess.run, cmd)",
        "launch_program = other; launch_program(subprocess.run, cmd)",
        "launch_program(callback, cmd, executable=image)",
        "registry.spawn('tool', cmd, executable=image)",
    ],
)
def test_3066_guard_finds_direct_launches(body: str) -> None:
    source = f"""
import subprocess
from wgsextract_cli.core.process_registry import launch_program
def f(self, cmd, image, tools, other, registry): {body}
"""
    assert {function for function, _line in direct_launches(source)} == {"f"}


def test_3066_repository_scan_finds_a_shadow_launcher(tmp_path: Path) -> None:
    module = tmp_path / SCAN_ROOTS[0] / "shadow.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        "def launch_program(factory, cmd): return factory(cmd)\n", encoding="utf-8"
    )
    with pytest.raises(AssertionError, match="shadow.py:1 in launch_program"):
        _check_repository(tmp_path)


def test_3066_guard_checks_class_creation_in_the_outer_scope() -> None:
    source = """
import subprocess
def outer():
    class Child(subprocess.Popen): ...
    class Dynamic(make_base(subprocess.run(cmd)), option=subprocess.call(cmd)):
        subprocess = None
"""
    assert list(direct_launches(source)) == [("outer", 5), ("outer", 5)]


def test_3066_guard_keeps_each_scope_apart() -> None:
    source = """
from wgsextract_cli.core.process_registry import launch_program
import subprocess as tool
def shadowed(tool): tool.run(["samtools"])
def local():
    import json as tool
    tool.run(["samtools"])
def module_name(): tool.run(["samtools"])
class Job:
    tool = None
    def method(self): tool.run(["samtools"])
def outer():
    import os as sp
    def inner(): sp.system("samtools")
    return lambda sp: sp.system("samtools")
def changed():
    global runner
    runner = tool
def later(): runner.run(["samtools"])
def replaced():
    def launch_program(launch, command): return launch(command)
    launch_program(tool.PIPE, ["samtools"])
"""
    assert [function for function, _line in direct_launches(source)] == [
        "module_name",
        "Job.method",
        "outer.inner",
        "later",
        "replaced.launch_program",
    ]


def test_3066_guard_accepts_the_launcher_and_types() -> None:
    source = """
import subprocess
from wgsextract_cli.core import process_registry
from .process_registry import launch_program as start
Process = subprocess.Popen[bytes]
class Child(subprocess.Popen[bytes]): ...
def f(process: subprocess.Popen, other: Process) -> subprocess.Popen:
    sp = subprocess
    kept: list[subprocess.Popen[bytes]] = []
    assert isinstance(process, subprocess.Popen)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process_registry.launch_program(sp.run, ["samtools"], stdin=sp.PIPE)
    return start(subprocess.Popen, ["samtools"], creationflags=flags)
"""
    assert list(direct_launches(source)) == []
