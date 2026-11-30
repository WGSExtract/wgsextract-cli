"""Guard the lazy API-to-runner boundary and decoupled VCF parameter specs."""

import ast
import subprocess
import sys
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"
PACKAGE = SOURCE / "wgsextract_cli"


def _imports(path: Path, *, eager_only: bool) -> Iterator[tuple[int, str]]:
    pending: list[ast.AST] = [
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    ]
    package = ".".join(path.parent.relative_to(SOURCE).parts)
    while pending:
        node = pending.pop()
        if eager_only and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield node.lineno, f"{module}.{alias.name}"
        else:
            pending.extend(ast.iter_child_nodes(node))


def _forbidden(directory: Path, target: str, *, eager_only: bool = False) -> list[str]:
    return sorted(
        f"{path.relative_to(PACKAGE)}:{line}: {module}"
        for path in directory.rglob("*.py")
        for line, module in _imports(path, eager_only=eager_only)
        if module == target or module.startswith(f"{target}.")
    )


def test_1718_api_dispatch_imports_command_runners_lazily() -> None:
    violations = _forbidden(PACKAGE / "api", "wgsextract_cli.commands", eager_only=True)
    assert not violations, "\n".join(violations)


def test_1718_vcf_specs_and_runners_do_not_import_each_others_layers() -> None:
    violations = _forbidden(PACKAGE / "api/vcf_specs", "wgsextract_cli.commands")
    violations += _forbidden(PACKAGE / "commands", "wgsextract_cli.api.vcf")
    assert not violations, "\n".join(violations)


def test_1718_vcf_runner_import_does_not_load_facade_through_registration() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
import wgsextract_cli.commands.vcf.basic

assert "wgsextract_cli.api.vcf" not in sys.modules
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )


def test_1786_core_does_not_import_execution_layers() -> None:
    upper = ("api", "cli", "commands", "main", "__main__", "server")
    targets = tuple(f"wgsextract_cli.{layer}." for layer in upper)
    violations = sorted(
        f"{path.relative_to(PACKAGE)}:{line}: {module}"
        for path in (PACKAGE / "core").rglob("*.py")
        for line, module in _imports(path, eager_only=False)
        if f"{module}.".startswith(targets)
    )
    assert not violations, "\n".join(violations)
