"""Static, fail-open test selection; never import application or test code."""

from __future__ import annotations

import ast
import fnmatch
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from importlib.util import resolve_name
from pathlib import Path
from typing import Any

from scripts.ci_scan_cache import digest, shared_entries
from scripts.ci_test_dependencies import (
    EXPLICIT_TEST_INPUTS,
    GENERATED_DOCS,
    ROOT,
    SCHEMA_SCRIPT_READERS,
    SITE_SOURCE_VALIDATORS,
    TOOL_CONFIG_READERS,
    docs_test_targets,
    gui_python_readers,
    is_test_filename,
    repository_guard_targets,
    schema_path,
    target_exists,
    test_inputs,
)

SITE_SOURCE_TEST = "tests/test_ci_site_sources.py"
NATIVE_UPSTREAM_TEST = "tests/test_ci_native_upstream.py"
CI_TESTS = (
    "tests/test_ci_changes.py",
    "tests/test_ci_bugfix_policy.py",
    "tests/test_ci_bugfix_red_green.py",
    "tests/test_ci_bugfix_verdict.py",
    "tests/test_ci_landing.py",
    "tests/test_ci_required.py",
    "tests/test_ci_scan_cache.py",
    "tests/test_ci_selection.py",
    "tests/test_ci_repository_paths.py",
    "tests/test_check_test_locators.py",
    "tests/test_ci_pr_metadata.py",
    "tests/test_github_actions_policy.py",
    "tests/test_macos_runner_policy.py",
    "tests/test_ci_installlab_apt.py",
    "tests/test_ci_codeql_scope_policy.py",
    "tests/test_ci_main_dedupe_policy.py",
    "tests/test_workflow_readiness.py",
    "tests/test_workflow_paths.py",
    SITE_SOURCE_TEST,
    "tests/test_python_size.py",
    "tests/test_ci_tighten_size_ceilings.py",
    "tests/test_test_smells.py",
    "tests/test_mypy_policy.py",
    "tests/test_ci_certify.py",
    "tests/test_ci_certify_remote.py",
    "tests/test_ci_reference_store.py",
    "tests/test_ci_scheduling.py",
    "tests/test_ci_moves.py",
    "tests/test_ci_impact_scopes.py",
    "tests/test_ci_impact_shadow.py",
    "tests/test_ci_impact_symbols.py",
    "tests/test_ci_impact_wide.py",
    "tests/test_ci_impact_gate.py",
    "tests/test_ci_impact_fetch.py",
    "tests/test_ci_auto_merge_watch.py",
    "tests/test_ci_release_latest.py",
    "tests/test_ci_release_gate.py",
    "tests/test_ci_release_gate_reuse.py",
    "tests/test_ci_capacity.py",
    "tests/test_ci_cache_prune.py",
    "tests/test_ci_efficiency_report.py",
    "tests/test_ci_test_usefulness.py",
    "tests/test_ci_test_budget.py",
    "tests/test_check_remote_resources.py",
    "tests/test_maintainer_downloads.py",
    NATIVE_UPSTREAM_TEST,
)
CI_TEST_HELPERS = frozenset(
    {"tests/ci_certify_helpers.py", "tests/ci_routing_helpers.py"}
)
SMOKE_TESTS = ("tests/test_microarray_vendor_formats.py", "tests/test_table_writer.py")
REMOTE_CERTIFICATION_TEST = "tests/test_ci_certify_remote.py"
REMOTE_CERTIFICATION_INPUTS = {
    REMOTE_CERTIFICATION_TEST,
    "scripts/ci_certify.py",
    "scripts/ci_certify_hosts.py",
    "scripts/ci_certify_remote.py",
    "scripts/ci_certify_remote_worker.py",
    "scripts/ci_certify_ssh.py",
}
OS_WORKFLOWS = {
    "ubuntu": ".github/workflows/ubuntu_ci.yml",
    "macos": ".github/workflows/macos_ci.yml",
    "windows": ".github/workflows/windows_ci.yml",
    "arm64": ".github/workflows/linux_arm64.yml",
}

# Build policy names from the package prefix so the selector's own literal
# scan doesn't mistake these comparisons for application dependencies.
APP_PACKAGE = "wgsextract_cli"
APP_PREFIX = APP_PACKAGE + "."
CLI_MAIN = APP_PREFIX + "main"
CLI_PARSER = APP_PREFIX + "cli.parser"
LAZY_LOADER = APP_PREFIX + "cli._lazy"
COMMAND_REGISTRY = APP_PREFIX + "commands.registry"
REGISTRATION_PREFIX = APP_PREFIX + "cli.registration."
HELP_INDEX = APP_PREFIX + "cli.help_index"
PACKAGE_SMOKE_FILES = frozenset(
    {
        "pyproject.toml",
        "scripts/build_package_artifacts.py",
        "scripts/gen_server_openapi.py",
        "scripts/package_smoke.py",
    }
)
PACKAGE_SMOKE_ROOT_MODULES = (
    "scripts.build_package_artifacts",
    "scripts.gen_server_openapi",
    HELP_INDEX,
    CLI_MAIN,
)
PACKAGE_SMOKE_PREFIXES = ("src/wgsextract_cli/", "scripts/")


def ci_path(path: str) -> bool:
    return not path.endswith(".md") and (
        path in CI_TESTS
        or path in CI_TEST_HELPERS
        or path
        in {
            "scripts/check_remote_resources.py",
            "scripts/check_python_size.py",
            "scripts/check_test_locators.py",
            "scripts/python_size_baseline.json",
            "scripts/test_smells.py",
            "scripts/ci_test_budget_baseline.json",
        }
        or path.startswith(".github/")
        or (path.startswith("scripts/ci_") and path.endswith(".py"))
    )


def _call_argument(call: ast.Call, index: int, keyword: str) -> ast.AST | None:
    if index < len(call.args):
        return call.args[index]
    return next((arg.value for arg in call.keywords if arg.arg == keyword), None)


# One module's import facts, independent of which other modules exist:
# (kind, value) operations replayed against a checkout's module set, and the
# string constants that ci_moves checks for renamed modules. Kinds: "statement"
# (import statements), "import" (literal dynamic imports), "reference" (patch
# targets and similar), "registry" (all-or-nothing registration targets) and
# "unsafe" (an import the scan cannot resolve).
FileScan = dict[str, list[Any]]
# Scans depend on this file and on the Python version's ast.
_SCANNER = Path(__file__).read_bytes() + sys.version.encode()


def scan_module(name: str, is_package: bool, tree: ast.Module) -> FileScan:
    package = name if is_package else name.rpartition(".")[0]
    ops: dict[tuple[str, str | tuple[str, ...]], None] = {}

    def add(kind: str, value: str | tuple[str, ...] = "") -> None:
        ops[(kind, value)] = None

    strings: set[str] = set()
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    builtin_names = {"__import__"}
    dynamic_names: set[str] = set()
    lazy_names = {"command_handler"}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            dynamic_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
        if isinstance(node, ast.ImportFrom) and node.module == "builtins":
            builtin_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "__import__"
            )
        if isinstance(node, ast.ImportFrom) and node.module == LAZY_LOADER:
            lazy_names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "command_handler"
            )
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                add("statement", alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = node.module or ""
            if node.level:
                parts = package.split(".")
                prefix = ".".join(parts[: len(parts) - node.level + 1])
                if node.module:
                    prefix += "." + node.module
            add("statement", prefix)
            for alias in node.names:
                add("statement", f"{prefix}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.add(node.value)
            # Patch targets and subprocess -m are useful, but not proof of an import.
            if node.value.startswith(APP_PREFIX):
                add("reference", node.value)
            if (
                name.startswith("tests.")
                and node.value
                in {
                    "wgsextract",
                    "wgsextract-cli",
                    "wgsextract_cli",
                }
                and isinstance(parents.get(node), (ast.List, ast.Tuple))
            ):
                add("reference", CLI_MAIN)
        elif isinstance(node, ast.Call):
            func = node.func
            builtin = (isinstance(func, ast.Name) and func.id in builtin_names) or (
                isinstance(func, ast.Attribute) and func.attr == "__import__"
            )
            dynamic = (
                builtin
                or (isinstance(func, ast.Name) and func.id in dynamic_names)
                or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            )
            lazy = isinstance(func, ast.Name) and func.id in lazy_names
            if not (dynamic or lazy):
                continue
            if builtin and (level := _call_argument(node, 4, "level")) is not None:
                if not (isinstance(level, ast.Constant) and level.value == 0):
                    add("unsafe")
                    continue
            argument = _call_argument(node, 0, "module" if lazy else "name")
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                target = argument.value
                if argument.value.startswith("."):
                    supplied = _call_argument(node, 1, "package")
                    if isinstance(supplied, ast.Constant) and isinstance(
                        supplied.value, str
                    ):
                        anchor = supplied.value
                    elif (
                        isinstance(supplied, ast.Name) and supplied.id == "__package__"
                    ):
                        anchor = package
                    else:
                        add("unsafe")
                        continue
                    try:
                        target = resolve_name(target, anchor)
                    except ImportError:
                        add("unsafe")
                        continue
                add("import", target)
                if (
                    builtin
                    and (names := _call_argument(node, 3, "fromlist")) is not None
                ):
                    if isinstance(names, ast.Constant) and names.value is None:
                        continue
                    if not isinstance(names, (ast.List, ast.Tuple)):
                        add("unsafe")
                        continue
                    for item in names.elts:
                        if (
                            isinstance(item, ast.Constant)
                            and isinstance(item.value, str)
                            and item.value != "*"
                        ):
                            add("import", f"{target}.{item.value}")
                        else:
                            add("unsafe")
            elif name == LAZY_LOADER:
                # Resolved at command_handler call sites, not on this shared
                # execution wrapper (which must not depend on every command).
                if not (
                    isinstance(argument, ast.Attribute)
                    and isinstance(argument.value, ast.Name)
                    and argument.value.id == "self"
                    and argument.attr == "_module"
                ):
                    add("unsafe")
            elif name == COMMAND_REGISTRY:
                targets = registry_targets(tree, argument)
                if targets is None:
                    add("unsafe")
                else:
                    add("registry", targets)
            else:
                add("unsafe")
    return {
        "ops": [[kind, value] for kind, value in ops],
        "strings": sorted(strings),
    }


def registry_targets(
    tree: ast.Module, argument: ast.AST | None
) -> tuple[str, ...] | None:
    """Resolve #804's finite CommandRegistration comprehension explicitly."""
    if not (
        isinstance(argument, ast.JoinedStr)
        and len(argument.values) == 2
        and isinstance(argument.values[0], ast.Constant)
        and argument.values[0].value == REGISTRATION_PREFIX
        and isinstance(argument.values[1], ast.FormattedValue)
        and isinstance(argument.values[1].value, ast.Attribute)
        and ast.unparse(argument.values[1].value) == "self.module"
    ):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.GeneratorExp):
            continue
        if not (
            isinstance(node.elt, ast.Call)
            and isinstance(node.elt.func, ast.Name)
            and node.elt.func.id == "CommandRegistration"
            and node.elt.args
            and isinstance(node.elt.args[0], ast.Name)
            and len(node.generators) == 1
        ):
            continue
        generator = node.generators[0]
        if (
            not isinstance(generator.target, ast.Name)
            or generator.target.id != node.elt.args[0].id
            or generator.ifs
            or not isinstance(generator.iter, (ast.Tuple, ast.List))
        ):
            return None
        targets = []
        for item in generator.iter.elts:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                return None
            targets.append(REGISTRATION_PREFIX + item.value)
        return tuple(targets)
    return None


def _scan_files(files: dict[str, Path]) -> dict[str, FileScan | None]:
    """Scan each file once per content; None marks an unreadable module."""
    keys: dict[str, str] = {}
    sources: dict[str, bytes] = {}
    scans: dict[str, FileScan | None] = {}
    for name, file in files.items():
        try:
            sources[name] = file.read_bytes()
        except OSError:
            scans[name] = None
            continue
        package = b"1" if file.name == "__init__.py" else b"0"
        keys[name] = digest(_SCANNER, name.encode(), package, sources[name])

    def build(missing: set[str]) -> dict[str, FileScan | None]:
        built: dict[str, FileScan | None] = {}
        for name, key in keys.items():
            if key not in missing or key in built:
                continue
            try:
                # As Path.read_text: UTF-8 with universal newlines.
                text = sources[name].decode("utf-8")
                text = text.replace("\r\n", "\n").replace("\r", "\n")
                built[key] = scan_module(
                    name, files[name].name == "__init__.py", ast.parse(text)
                )
            except (SyntaxError, ValueError):
                built[key] = None
        return built

    entries = shared_entries("file-scans", set(keys.values()), build)
    scans.update((name, entries[key]) for name, key in keys.items())
    return scans


class ImportGraph:
    """Module edges include package initializers and literal lazy registries."""

    def __init__(
        self,
        root: Path,
        *,
        files: dict[str, Path] | None = None,
        parse: Callable[[Path], ast.Module] | None = None,
    ) -> None:
        self.root = root
        self.files = self.checkout_files(root) if files is None else files
        self.edges: dict[str, set[str]] = {}
        self.import_edges: dict[str, set[str]] = {}
        self.fixture_cache: dict[tuple[Path, bool], set[str]] = {}
        self.reach_cache: dict[tuple[str, bool], frozenset[str]] = {}
        self.unsafe: set[str] = set()
        self.scans: dict[str, FileScan | None] = {}
        if parse is None:
            self.scans = _scan_files(self.files)
        for name, file in self.files.items():
            try:
                if parse is not None:
                    self.scans[name] = scan_module(
                        name, file.name == "__init__.py", parse(file)
                    )
            except (SyntaxError, ValueError, OSError):
                self.scans[name] = None
            scan = self.scans[name]
            if scan is None:
                self.edges[name] = set()
                self.unsafe.add(name)
                continue
            imports, references = self.resolve(name, file, scan)
            self.import_edges[name] = imports
            self.edges[name] = imports | references

    @staticmethod
    def checkout_files(root: Path) -> dict[str, Path]:
        files = {}
        if (conftest := root / "conftest.py").is_file():
            files["conftest"] = conftest
        for base in (root / "src", root):
            directories = (
                ("wgsextract_cli",) if base.name == "src" else ("tests", "scripts")
            )
            for directory in directories:
                for file in (base / directory).rglob("*.py"):
                    parts = file.relative_to(base).with_suffix("").parts
                    name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
                    files[name] = file
        return files

    def module(self, name: str) -> set[str]:
        # pytest's pythonpath includes tests/, so `import smoke_utils` loads
        # tests/smoke_utils.py just as `import test_reader` loads a test module.
        first = name.split(".", 1)[0]
        if first not in self.files and f"tests.{first}" in self.files:
            name = f"tests.{name}"
        parts = name.split(".")
        return {
            ".".join(parts[:length])
            for length in range(1, len(parts) + 1)
            if ".".join(parts[:length]) in self.files
        }

    def resolve(
        self, name: str, file: Path, scan: FileScan
    ) -> tuple[set[str], set[str]]:
        """Replay a module's scan against this checkout's modules."""
        package = name if file.name == "__init__.py" else name.rpartition(".")[0]
        result = self.module(package) - {name}
        references: set[str] = set()
        for kind, value in scan["ops"]:
            if kind in {"statement", "import"}:
                result.update(self.module(value))
            elif kind == "reference":
                references.update(self.module(value))
            elif kind == "registry" and all(target in self.files for target in value):
                for target in value:
                    result.update(self.module(target))
            else:
                self.unsafe.add(name)
        return result, references

    def reaches(self, name: str, *, imports_only: bool = False) -> frozenset[str]:
        key = (name, imports_only)
        if key in self.reach_cache:
            return self.reach_cache[key]
        edges = self.import_edges if imports_only else self.edges
        seen: set[str] = set()
        pending = [name]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(edges.get(current, set()) - seen)
        self.reach_cache[key] = frozenset(seen)
        return self.reach_cache[key]

    def fixture_dependencies(
        self, directory: Path, *, imports_only: bool = False
    ) -> set[str]:
        """Tests implicitly import conftest and its shared helper dependencies."""
        key = (directory, imports_only)
        if key in self.fixture_cache:
            return self.fixture_cache[key]
        dependencies: set[str] = set()

        for parent in (directory, *directory.parents):
            if not parent.is_relative_to(self.root):
                break
            conftest = parent / "conftest.py"
            name = ".".join(conftest.relative_to(self.root).with_suffix("").parts)
            if name in self.files:
                dependencies.update(self.reaches(name, imports_only=imports_only))
        self.fixture_cache[key] = dependencies
        return dependencies


@cache
def import_graph(root: Path = ROOT) -> ImportGraph:
    return ImportGraph(root.resolve())


@dataclass(frozen=True)
class SelectionContext:
    tests: dict[str, str]
    by_path: dict[str, str]
    direct_closures: dict[str, frozenset[str]]
    closures: dict[str, frozenset[str]]


@cache
def selection_context(root: Path) -> SelectionContext:
    """Per-checkout graph views, shared by every selection query."""
    graph = import_graph(root)
    tests = {
        file.relative_to(root).as_posix(): name
        for name, file in graph.files.items()
        if name.startswith("tests.") and is_test_filename(file.name)
    }
    direct_closures = {test: graph.reaches(name) for test, name in tests.items()}
    return SelectionContext(
        tests=tests,
        by_path={
            file.relative_to(root).as_posix(): name
            for name, file in graph.files.items()
        },
        direct_closures=direct_closures,
        closures={
            test: direct_closures[test]
            | graph.fixture_dependencies((root / test).parent)
            for test in tests
        },
    )


@cache
def _glob_inputs(root: Path) -> tuple[tuple[str, frozenset[str]], ...]:
    """Test inputs that can match other paths; the rest match only themselves."""
    return tuple(
        (pattern, readers)
        for pattern, readers in test_inputs(root).items()
        if any(character in pattern for character in "*?[")
    )


def select_tests(
    paths: list[str], *, repository: Path = ROOT, known_only: bool = False
) -> list[str] | str:
    """Return affected files, or 'all' for uncertainty unless collecting known users."""
    root = repository.resolve()
    graph = import_graph(root)
    context = selection_context(root)
    tests = context.tests
    selected = {
        target.split("::")[0]
        for target in docs_test_targets(paths, repository=root)
        if target.split("::")[0] in tests
    }
    selected.update(
        test
        for test in repository_guard_targets(paths, repository=root)
        if test in tests
    )
    changed_modules: set[str] = set()
    ci_modules: set[str] = set()
    inputs = test_inputs(root)
    by_path = context.by_path
    direct_closures = context.direct_closures
    closures = context.closures
    for path in paths:
        if path.endswith(".md") or path in GENERATED_DOCS:
            continue
        if ci_path(path):
            selected.update(test for test in CI_TESTS if test in tests)
        schema = schema_path(path)
        if not known_only and (
            path in {"pyproject.toml", "pixi.toml", "pixi.lock"}
            or (
                path.startswith("src/wgsextract_cli/")
                and not path.endswith(".py")
                and not schema
            )
            # Shared test modules select their importers through the graph.
            or (
                path.startswith("tests/")
                and path not in CI_TEST_HELPERS
                and (
                    Path(path).name == "conftest.py"
                    or path.startswith(("tests/fixtures/", "tests/data/"))
                    or path not in by_path
                )
            )
        ):
            return "all"
        readers = {
            test
            for pattern, modules in (
                *([(path, inputs[path])] if path in inputs else []),
                *_glob_inputs(root),
            )
            if path == pattern or fnmatch.fnmatchcase(path, pattern)
            for test in modules
            if ci_path(path)
            or test not in CI_TESTS
            or test in EXPLICIT_TEST_INPUTS.get(path, ())
            or test in TOOL_CONFIG_READERS.get(path, ())
        }
        if path.startswith("gui/") and path.endswith(".py"):
            readers.update(
                test
                for test in gui_python_readers(path, inputs)
                if test not in CI_TESTS or ci_path(path)
            )
        if schema:
            readers.update(SCHEMA_SCRIPT_READERS)
        selected.update(readers & tests.keys())
        reader_modules = {by_path[reader] for reader in readers if reader in by_path}
        reader_closures = direct_closures if ci_path(path) else closures
        selected.update(
            test
            for test, reached in reader_closures.items()
            if reached & reader_modules
        )
        if path in tests:
            selected.add(path)
        if path in by_path:
            (ci_modules if ci_path(path) else changed_modules).add(by_path[path])
        elif not known_only and not schema and path not in TOOL_CONFIG_READERS:
            if path.startswith("src/wgsextract_cli/") or (
                not readers
                and not ci_path(path)
                and (
                    (path.endswith(".py") and not path.startswith("gui/"))
                    or not path.startswith(("gui/", "native/", "site/", "site_src/"))
                )
            ):
                return "all"
    if changed_modules:
        for test, reached in closures.items():
            if not known_only and reached & graph.unsafe:
                if CLI_MAIN in reached or CLI_PARSER in reached:
                    return "all"
                selected.add(test)
            if reached & changed_modules:
                selected.add(test)
    selected.update(
        test for test, reached in direct_closures.items() if reached & ci_modules
    )
    return sorted(selected)


def ready_test_selection(
    paths: list[str], selection: list[str] | str, *, repository: Path = ROOT
) -> list[str]:
    """Omit measured slow modules only from broad, unproven fallback coverage."""
    if isinstance(selection, list):
        return selection
    from scripts.ci_test_tiers import fast_test

    root = repository.resolve()
    known = select_tests(paths, repository=root, known_only=True)
    assert isinstance(known, list)
    return sorted(
        set(known) | {test for test in selection_context(root).tests if fast_test(test)}
    )


def os_selection(
    paths: list[str],
    selection: list[str] | str,
    *,
    cli: bool,
    repository: Path = ROOT,
) -> dict[str, list[str] | str]:
    if cli:
        return dict.fromkeys(OS_WORKFLOWS, selection)
    remote = bool(REMOTE_CERTIFICATION_INPUTS.intersection(paths))
    result: dict[str, list[str] | str] = {}
    for os, workflow in OS_WORKFLOWS.items():
        smoke = workflow in paths or ".github/workflows/os_tests.yml" in paths
        # The supervisor exercises native Windows jobs and POSIX process groups.
        candidates = [
            *(SMOKE_TESTS if smoke else ()),
            *([REMOTE_CERTIFICATION_TEST] if remote else []),
        ]
        result[os] = [test for test in candidates if target_exists(test, repository)]
    return result


def package_smoke_required(paths: list[str], *, repository: Path = ROOT) -> bool:
    """True when build config, build hooks, CLI entry point, or reached modules changed."""
    if any(path in PACKAGE_SMOKE_FILES for path in paths):
        return True
    python_paths = [path for path in paths if path.endswith(".py")]
    if not python_paths:
        return False
    root = repository.resolve()
    graph = import_graph(root)
    by_path = selection_context(root).by_path
    reached: set[str] = set()
    for root_module in PACKAGE_SMOKE_ROOT_MODULES:
        if root_module in graph.files:
            reached.update(graph.reaches(root_module, imports_only=True))
    unsafe_hook = bool(reached & graph.unsafe)
    for path in python_paths:
        module = by_path.get(path)
        if module is not None:
            if module in reached:
                return True
            if unsafe_hook and path.startswith(PACKAGE_SMOKE_PREFIXES):
                return True
        elif path.startswith(PACKAGE_SMOKE_PREFIXES):
            # Deleted or moved package/script modules fail open so broken
            # hook or entry-point imports are caught before release.
            return True
    return False


def ci_test_targets(paths: list[str], *, repository: Path = ROOT) -> list[str]:
    """Baseline policy checks plus actual CI script/action dependency readers."""
    selected = select_tests(
        [path for path in paths if ci_path(path)], repository=repository
    )
    if isinstance(selected, str):
        return [test for test in CI_TESTS if target_exists(test, repository)]
    if any(
        path.startswith(("native/", "packaging/")) and not path.endswith(".md")
        for path in paths
    ) and target_exists(NATIVE_UPSTREAM_TEST, repository):
        selected = sorted({*selected, NATIVE_UPSTREAM_TEST})
    if SITE_SOURCE_VALIDATORS.intersection(paths) and target_exists(
        SITE_SOURCE_TEST, repository
    ):
        return sorted({*selected, SITE_SOURCE_TEST})
    return selected
