"""Guard the lazy API-to-runner boundary and independent parameter specs."""

import ast
import inspect
import pickle
import subprocess
import sys
from collections.abc import Iterable, Iterator
from importlib.util import resolve_name
from pathlib import Path

from scripts.ci_select_tests import import_graph
from wgsextract_cli import api

SOURCE = Path(__file__).resolve().parents[1] / "src"
PACKAGE = SOURCE / "wgsextract_cli"
API = PACKAGE / "api"
API_PACKAGE = "wgsextract_cli.api"
COMMANDS = "wgsextract_cli.commands"
FACADES = {
    f"wgsextract_cli.api.{path.stem}" for path in (API / "_specs").glob("[a-z]*.py")
} | {"wgsextract_cli.api.vcf"}
EXPORTS = {f"{API_PACKAGE}._public", f"{API_PACKAGE}._exports"}


def _imports(path: Path, *, eager_only: bool) -> Iterator[tuple[int, str, bool]]:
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
                yield node.lineno, alias.name, alias.name == API_PACKAGE
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                target = f"{module}.{alias.name}"
                flat_api = target == API_PACKAGE or (
                    module == API_PACKAGE
                    and (not alias.name.startswith("_") or alias.name == "__all__")
                )
                yield node.lineno, target, flat_api
        else:
            pending.extend(ast.iter_child_nodes(node))


def _forbidden(
    paths: Iterable[Path],
    targets: set[str],
    *,
    eager_only: bool = False,
    forbid_flat_api: bool = False,
) -> list[str]:
    prefixes = tuple(f"{target}." for target in targets)
    return sorted(
        f"{path.relative_to(PACKAGE)}:{line}: {module}"
        for path in paths
        for line, module, flat_api in _imports(path, eager_only=eager_only)
        if module in targets
        or module.startswith(prefixes)
        or (forbid_flat_api and flat_api)
    )


def test_1718_api_dispatch_imports_command_runners_lazily() -> None:
    violations = _forbidden(API.rglob("*.py"), {COMMANDS}, eager_only=True)
    assert not violations, "\n".join(violations)


def test_1785_parameter_specs_do_not_import_runners_or_dispatch() -> None:
    specs = [
        *(API / "_specs").rglob("*.py"),
        *(API / "vcf_specs").rglob("*.py"),
        *API.glob("_ref_*.py"),
        *(API / name for name in ("_arguments.py", "_params.py", "_shared.py")),
    ]
    violations = _forbidden(
        specs,
        {
            COMMANDS,
            "wgsextract_cli.cli",
            "wgsextract_cli.server",
            f"{API_PACKAGE}._cli",
            f"{API_PACKAGE}._runtime",
            f"{API_PACKAGE}._schema",
        }
        | FACADES
        | EXPORTS,
        forbid_flat_api=True,
    )
    assert not violations, "\n".join(violations)


def test_2606_inline_reference_admission_does_not_import_cli_or_jobs() -> None:
    graph = import_graph(SOURCE.parent)
    imports = graph.reaches(f"{API_PACKAGE}._reference_admission", imports_only=True)
    forbidden = {
        f"wgsextract_cli.{module}"
        for module in (
            "cli.dispatch",
            "cli.online_only",
            "server.job_paths",
            "server.operation_catalogue",
            "server.operation_lookup",
        )
    }
    assert not (unexpected := sorted(forbidden & imports)), unexpected


def test_1785_runners_and_registration_use_specs_not_dispatch() -> None:
    runners = list((PACKAGE / "commands").rglob("*.py"))
    registration = list((PACKAGE / "cli/registration").rglob("*.py"))
    support = "wgsextract_cli.api.support"
    violations = _forbidden(registration, FACADES | EXPORTS, forbid_flat_api=True)
    violations += _forbidden(
        runners, FACADES - {support} | EXPORTS, forbid_flat_api=True
    )
    # report-issue invokes support's public report builders, not a command dispatcher.
    violations += _forbidden(runners, {support}, eager_only=True)
    assert not violations, "\n".join(violations)


def test_1785_runner_and_parser_imports_do_not_load_dispatch_facades() -> None:
    """#1785/#1788: parsing must not eagerly import facades or command helpers."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"""
import sys
import wgsextract_cli.commands.align
import wgsextract_cli.commands.bam
import wgsextract_cli.commands.vcf.basic
from wgsextract_cli.cli.help import command_index
from wgsextract_cli.cli.parser import build_parser

facades = {sorted(FACADES)!r}
assert not (loaded := set(facades).intersection(sys.modules)), loaded
command_index(build_parser()[0])
assert not (loaded := set(facades).intersection(sys.modules)), loaded
for package in ("wgsextract_cli.commands._lineage", "wgsextract_cli.commands._microarray"):
    assert not (loaded := [
        name for name in sys.modules if name == package or name.startswith(package + ".")
    ]), loaded
""",
        ],
        cwd=SOURCE.parent,
        check=True,
    )


def test_1785_legacy_param_pickle_path_and_source_discovery() -> None:
    legacy = pickle.loads(b"cwgsextract_cli.api.reads\nReadsAlignParams\n.")
    assert legacy is api.ReadsAlignParams
    assert "class ReadsAlignParams(" in inspect.getsource(legacy)
    params = api.ReadsAlignParams(r1="sample.fastq")
    assert pickle.loads(pickle.dumps(params)) == params


def test_1786_core_does_not_import_execution_layers() -> None:
    upper = ("api", "cli", "commands", "main", "__main__", "server")
    violations = _forbidden(
        (PACKAGE / "core").rglob("*.py"), {f"wgsextract_cli.{layer}" for layer in upper}
    )
    assert not violations, "\n".join(violations)
