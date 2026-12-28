"""Static, fail-open test selection; never import application or test code."""

from __future__ import annotations

import fnmatch
from functools import cache
from pathlib import Path

from scripts._ci_select_ast import (
    _bound_literal_attrs as _bound_literal_attrs,
)
from scripts._ci_select_ast import (
    _call_argument as _call_argument,
)
from scripts._ci_select_ast import (
    _dotted_chain_attrs as _dotted_chain_attrs,
)
from scripts._ci_select_ast import (
    _enclosing_function as _enclosing_function,
)
from scripts._ci_select_ast import (
    _index_name_uses as _index_name_uses,
)
from scripts._ci_select_ast import (
    _is_argv_passthrough_expr as _is_argv_passthrough_expr,
)
from scripts._ci_select_ast import (
    _is_build_parser_call as _is_build_parser_call,
)
from scripts._ci_select_ast import (
    _is_lazy_true_build_parser as _is_lazy_true_build_parser,
)
from scripts._ci_select_ast import (
    _is_module_level as _is_module_level,
)
from scripts._ci_select_ast import (
    _is_non_name_rebind as _is_non_name_rebind,
)
from scripts._ci_select_ast import (
    _is_sys_argv_slice as _is_sys_argv_slice,
)
from scripts._ci_select_ast import (
    _is_verified_patch_receiver as _is_verified_patch_receiver,
)
from scripts._ci_select_ast import (
    _lazy_export_table as _lazy_export_table,
)
from scripts._ci_select_ast import (
    _mutated_or_rebound_names as _mutated_or_rebound_names,
)
from scripts._ci_select_ast import (
    _non_name_binding as _non_name_binding,
)
from scripts._ci_select_ast import (
    _runtime_nodes as _runtime_nodes,
)
from scripts._ci_select_ast import (
    _top_level_defined_names as _top_level_defined_names,
)
from scripts._ci_select_ast import (
    _unconditional_patch_bindings as _unconditional_patch_bindings,
)
from scripts._ci_select_ast import (
    _unconditional_top_level_aliases as _unconditional_top_level_aliases,
)
from scripts._ci_select_cli_groups import (
    _SUBPROCESS_SINK_METHODS as _SUBPROCESS_SINK_METHODS,
)
from scripts._ci_select_cli_groups import (
    _extract_argv_group as _extract_argv_group,
)
from scripts._ci_select_cli_groups import (
    _extract_groups_from_elts as _extract_groups_from_elts,
)
from scripts._ci_select_cli_groups import (
    _fixture_decorator_names as _fixture_decorator_names,
)
from scripts._ci_select_cli_groups import (
    _flatten_inline_seq as _flatten_inline_seq,
)
from scripts._ci_select_cli_groups import (
    _flatten_seq_expr as _flatten_seq_expr,
)
from scripts._ci_select_cli_groups import (
    _is_any_fixture_decorator_call as _is_any_fixture_decorator_call,
)
from scripts._ci_select_cli_groups import (
    _is_inline_exec_arg as _is_inline_exec_arg,
)
from scripts._ci_select_cli_groups import (
    _is_pytest_fixture_decorator as _is_pytest_fixture_decorator,
)
from scripts._ci_select_cli_groups import (
    _is_verified_monkeypatch_arg as _is_verified_monkeypatch_arg,
)
from scripts._ci_select_cli_groups import (
    _overrides_monkeypatch_fixture as _overrides_monkeypatch_fixture,
)
from scripts._ci_select_cli_groups import (
    _parametrized_param_variants as _parametrized_param_variants,
)
from scripts._ci_select_cli_groups import (
    _pytest_aliases as _pytest_aliases,
)
from scripts._ci_select_cli_groups import (
    _pytest_monkeypatch_class_aliases as _pytest_monkeypatch_class_aliases,
)
from scripts._ci_select_cli_groups import (
    _recognized_exec_sinks as _recognized_exec_sinks,
)
from scripts._ci_select_cli_groups import (
    _resolve_local_unmutated_seq as _resolve_local_unmutated_seq,
)
from scripts._ci_select_cli_groups import (
    _scan_cli_groups as _scan_cli_groups,
)
from scripts._ci_select_cli_groups import (
    _scan_cli_groups_inner as _scan_cli_groups_inner,
)
from scripts._ci_select_cli_groups import (
    _verify_imported_wrapper_calls as _verify_imported_wrapper_calls,
)
from scripts._ci_select_constants import (
    _CLI_ALWAYS_ALL_BOUNDARY as _CLI_ALWAYS_ALL_BOUNDARY,
)
from scripts._ci_select_constants import (
    _GLOBAL_BOOL_FLAGS as _GLOBAL_BOOL_FLAGS,
)
from scripts._ci_select_constants import (
    _GLOBAL_VALUE_FLAGS as _GLOBAL_VALUE_FLAGS,
)
from scripts._ci_select_constants import (
    _SAFE_PARSER_NON_BUILDER_EXPORTS as _SAFE_PARSER_NON_BUILDER_EXPORTS,
)
from scripts._ci_select_constants import (
    APP_PACKAGE as APP_PACKAGE,
)
from scripts._ci_select_constants import (
    APP_PREFIX as APP_PREFIX,
)
from scripts._ci_select_constants import (
    CI_TEST_HELPERS as CI_TEST_HELPERS,
)
from scripts._ci_select_constants import (
    CLI_BOUNDARY as CLI_BOUNDARY,
)
from scripts._ci_select_constants import (
    CLI_DUNDER_MAIN as CLI_DUNDER_MAIN,
)
from scripts._ci_select_constants import (
    CLI_HELP as CLI_HELP,
)
from scripts._ci_select_constants import (
    CLI_HELPERS as CLI_HELPERS,
)
from scripts._ci_select_constants import (
    CLI_MAIN as CLI_MAIN,
)
from scripts._ci_select_constants import (
    CLI_PARSER as CLI_PARSER,
)
from scripts._ci_select_constants import (
    COMMAND_REGISTRY as COMMAND_REGISTRY,
)
from scripts._ci_select_constants import (
    HELP_INDEX as HELP_INDEX,
)
from scripts._ci_select_constants import (
    IN_PROCESS_CLI as IN_PROCESS_CLI,
)
from scripts._ci_select_constants import (
    LAZY_LOADER as LAZY_LOADER,
)
from scripts._ci_select_constants import (
    NATIVE_UPSTREAM_TEST as NATIVE_UPSTREAM_TEST,
)
from scripts._ci_select_constants import (
    OS_WORKFLOWS as OS_WORKFLOWS,
)
from scripts._ci_select_constants import (
    PACKAGE_SMOKE_FILES as PACKAGE_SMOKE_FILES,
)
from scripts._ci_select_constants import (
    PACKAGE_SMOKE_PREFIXES as PACKAGE_SMOKE_PREFIXES,
)
from scripts._ci_select_constants import (
    PACKAGE_SMOKE_ROOT_MODULES as PACKAGE_SMOKE_ROOT_MODULES,
)
from scripts._ci_select_constants import (
    REGISTRATION_PREFIX as REGISTRATION_PREFIX,
)
from scripts._ci_select_constants import (
    REMOTE_CERTIFICATION_INPUTS as REMOTE_CERTIFICATION_INPUTS,
)
from scripts._ci_select_constants import (
    REMOTE_CERTIFICATION_TEST as REMOTE_CERTIFICATION_TEST,
)
from scripts._ci_select_constants import (
    SITE_SOURCE_TEST as SITE_SOURCE_TEST,
)
from scripts._ci_select_constants import (
    SMOKE_TESTS as SMOKE_TESTS,
)
from scripts._ci_select_constants import (
    VCF_CLI_HELPERS as VCF_CLI_HELPERS,
)
from scripts._ci_select_constants import (
    VCF_PIPELINE_HELPERS as VCF_PIPELINE_HELPERS,
)
from scripts._ci_select_constants import (
    VEP_PGS_HELPERS as VEP_PGS_HELPERS,
)
from scripts._ci_select_constants import (
    FileScan as FileScan,
)
from scripts._ci_select_graph import (
    ImportGraph as ImportGraph,
)
from scripts._ci_select_graph import (
    SelectionContext as SelectionContext,
)
from scripts._ci_select_scan import (
    _SCANNER as _SCANNER,
)
from scripts._ci_select_scan import (
    _scan_files as _scan_files,
)
from scripts._ci_select_scan import (
    registry_command_map as registry_command_map,
)
from scripts._ci_select_scan import (
    registry_targets as registry_targets,
)
from scripts._ci_select_scan import (
    scan_module as scan_module,
)
from scripts._ci_select_verifiers import (
    _VCF_TRUSTED_HELPERS as _VCF_TRUSTED_HELPERS,
)
from scripts._ci_select_verifiers import (
    _has_no_trusted_helper_rebindings as _has_no_trusted_helper_rebindings,
)
from scripts._ci_select_verifiers import (
    _has_only_constant_defaults as _has_only_constant_defaults,
)
from scripts._ci_select_verifiers import (
    _is_real_build_parser_invocation as _is_real_build_parser_invocation,
)
from scripts._ci_select_verifiers import (
    _is_verified_cache_decorator as _is_verified_cache_decorator,
)
from scripts._ci_select_verifiers import (
    _is_verified_cached_parser_wrapper as _is_verified_cached_parser_wrapper,
)
from scripts._ci_select_verifiers import (
    _is_verified_cli_helpers as _is_verified_cli_helpers,
)
from scripts._ci_select_verifiers import (
    _is_verified_direct_build_parser_call as _is_verified_direct_build_parser_call,
)
from scripts._ci_select_verifiers import (
    _is_verified_in_process_cli as _is_verified_in_process_cli,
)
from scripts._ci_select_verifiers import (
    _is_verified_install_cached_build_parser as _is_verified_install_cached_build_parser,
)
from scripts._ci_select_verifiers import (
    _is_verified_lazy_main as _is_verified_lazy_main,
)
from scripts._ci_select_verifiers import (
    _is_verified_lazy_parser as _is_verified_lazy_parser,
)
from scripts._ci_select_verifiers import (
    _is_verified_real_build_parser_getter as _is_verified_real_build_parser_getter,
)
from scripts._ci_select_verifiers import (
    _is_verified_vcf_cli_helpers as _is_verified_vcf_cli_helpers,
)
from scripts._ci_select_verifiers import (
    _strip_docstring_and_imports as _strip_docstring_and_imports,
)
from scripts._ci_select_verifiers import (
    _verified_functools_cache_bindings as _verified_functools_cache_bindings,
)
from scripts.ci_macos_routes import MACOS_PATH, macos_only_test, macos_platform_relevant
from scripts.ci_test_dependencies import (
    EXPLICIT_TEST_INPUTS,
    GENERATED_DOCS,
    PACKAGED_ASSET_READERS,
    ROOT,
    SCHEMA_SCRIPT_READERS,
    SITE_SOURCE_VALIDATORS,
    TOOL_CONFIG_READERS,
    docs_test_targets,
    gui_python_readers,
    is_test_filename,
    marked_test_modules,
    repository_guard_targets,
    schema_path,
    target_exists,
    test_inputs,
)


def ci_policy_tests(repository: Path = ROOT) -> frozenset[str]:
    return marked_test_modules(repository.resolve(), "CI_POLICY")


def ci_path(
    path: str,
    removed_ci_tests: frozenset[str] = frozenset(),
    *,
    repository: Path = ROOT,
) -> bool:
    return not path.endswith(".md") and (
        path in removed_ci_tests
        or (path.startswith("tests/") and path in ci_policy_tests(repository))
        or path in CI_TEST_HELPERS
        or path
        in {
            ".gitleaks.toml",
            ".pre-commit-config.yaml",
            "scripts/check_env_settings.py",
            "scripts/check_env_settings_allowlist.json",
            "scripts/check_machine_paths.py",
            "scripts/check_machine_paths_allowlist.json",
            "scripts/check_main_checkout.py",
            "scripts/check_remote_resources.py",
            "scripts/check_terminology.py",
            "scripts/check_terminology_allowlist.json",
            "scripts/check_terminology_baseline.json",
            "scripts/check_test_locators.py",
            "scripts/test_smells.py",
            "scripts/ci_test_budget_baseline.json",
            "scripts/ci_bugfix_go_cases.go",
            "scripts/ci_bugfix_node_cases.mjs",
            "scripts/ci_bugfix_node_reporter.mjs",
        }
        or path.startswith(".github/")
        or (
            path.startswith(("scripts/ci_", "scripts/_ci_select_"))
            and path.endswith(".py")
        )
    )


@cache
def import_graph(root: Path = ROOT) -> ImportGraph:
    return ImportGraph(root.resolve())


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
    paths: list[str],
    *,
    repository: Path = ROOT,
    known_only: bool = False,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str] | str:
    """Return affected files, or 'all' for uncertainty unless collecting known users."""
    root = repository.resolve()
    graph = import_graph(root)
    context = selection_context(root)
    tests = context.tests
    policy_tests = ci_policy_tests(root)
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
        is_ci = ci_path(path, removed_ci_tests, repository=root)
        if is_ci:
            selected.update(policy_tests & tests.keys())
        schema = schema_path(path)
        packaged_readers = PACKAGED_ASSET_READERS.get(path)
        known_packaged_asset = bool(
            packaged_readers
            and (root / path).is_file()
            and all(reader in by_path for reader in packaged_readers)
        )
        if not known_only and (
            path in {"pyproject.toml", "pixi.toml", "pixi.lock"}
            or (
                path.startswith("src/wgsextract_cli/")
                and not path.endswith(".py")
                and not schema
                and not known_packaged_asset
            )
            # Shared test modules select their importers through the graph;
            # non-Python test scripts/fixtures with declared readers narrow below.
            or (
                path.startswith("tests/")
                and path not in CI_TEST_HELPERS
                and path not in removed_ci_tests
                and (
                    Path(path).name == "conftest.py"
                    or path.startswith(("tests/fixtures/", "tests/data/"))
                    or (path.endswith(".py") and path not in by_path)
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
            if is_ci
            or test not in policy_tests
            or test in EXPLICIT_TEST_INPUTS.get(path, ())
            or test in TOOL_CONFIG_READERS.get(path, ())
        }
        if path.startswith("gui/") and path.endswith(".py"):
            readers.update(
                test
                for test in gui_python_readers(path, inputs)
                if test not in policy_tests or is_ci
            )
        if schema:
            readers.update(SCHEMA_SCRIPT_READERS)
        if packaged_readers:
            readers.update(packaged_readers)
        selected.update(readers & tests.keys())
        reader_modules = {by_path[reader] for reader in readers if reader in by_path}
        if reader_modules:
            reader_closures = direct_closures if is_ci else closures
            selected.update(
                test
                for test, reached in reader_closures.items()
                if not reached.isdisjoint(reader_modules)
            )
        if path in tests:
            selected.add(path)
        if path in by_path:
            (ci_modules if is_ci else changed_modules).add(by_path[path])
        elif known_packaged_asset and packaged_readers:
            changed_modules.update(by_path[reader] for reader in packaged_readers)
        elif not known_only and not schema and path not in TOOL_CONFIG_READERS:
            if path.startswith("src/wgsextract_cli/") or (
                not readers
                and not is_ci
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
    if ci_modules:
        selected.update(
            test
            for test, reached in direct_closures.items()
            if not reached.isdisjoint(ci_modules)
        )
    return sorted(selected)


def explain_selection(
    changed: str,
    test: str,
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> str:
    """Explain why ``test`` is (or is not) selected when ``changed`` is modified."""
    root = repository.resolve()
    selection = select_tests(
        [changed], repository=root, removed_ci_tests=removed_ci_tests
    )
    context = selection_context(root)
    if selection != "all" and test not in selection:
        return f"not selected: {test} is not affected by {changed}"
    if changed == test:
        return f"direct test file: {test}"
    if any(
        target.split("::")[0] == test
        for target in docs_test_targets([changed], repository=root)
    ):
        return f"docs target: {changed} -> {test}"
    if test in repository_guard_targets([changed], repository=root):
        return f"repository guard: {changed} -> {test}"
    is_ci = ci_path(changed, removed_ci_tests, repository=root)
    if is_ci and test in ci_policy_tests(root):
        return f"ci policy test: {changed} -> {test}"
    graph = import_graph(root)
    changed_mod = context.by_path.get(changed)
    test_mod = context.by_path.get(test)
    if changed_mod and test_mod:
        path = graph.shortest_path(test_mod, changed_mod)
        if path is not None:
            return "import path: " + " -> ".join(path)
        # Check conftest.py fixture dependencies along parent directories.
        directory = (root / test).parent
        while True:
            conftest = directory / "conftest.py"
            if conftest.is_file():
                rel = conftest.relative_to(root).as_posix()
                conftest_mod = context.by_path.get(rel)
                if conftest_mod:
                    cpath = graph.shortest_path(conftest_mod, changed_mod)
                    if cpath is not None:
                        return f"fixture path: {test_mod} -> " + " -> ".join(cpath)
            if directory == root / "tests" or directory == root:
                break
            directory = directory.parent
        reached = context.closures.get(test, frozenset())
        unsafe_hit = sorted(reached & graph.unsafe)
        if unsafe_hit:
            return f"unsafe dependency: {test_mod} reaches {', '.join(unsafe_hit[:5])}"
    if selection == "all":
        return f"fallback (all): {changed} triggers full-suite fallback"
    return f"test input reader: {changed} -> {test}"


def ready_test_selection(
    paths: list[str],
    selection: list[str] | str,
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str]:
    """Omit measured slow modules only from broad, unproven fallback coverage."""
    if isinstance(selection, list):
        return selection
    from scripts.ci_test_tiers import fast_test

    root = repository.resolve()
    known = select_tests(
        paths, repository=root, known_only=True, removed_ci_tests=removed_ci_tests
    )
    assert isinstance(known, list)
    return sorted(
        set(known) | {test for test in selection_context(root).tests if fast_test(test)}
    )


ARM64_IMPUTATION_TEST = "tests/test_imputation.py"
ARM64_PLATFORM_FILES = frozenset(
    {
        "conftest.py",
        "install.sh",
        "pixi.lock",
        "pixi.toml",
        "pyproject.toml",
        "tests/conftest.py",
        ARM64_IMPUTATION_TEST,
        "uninstall.sh",
        ".github/workflows/linux_arm64.yml",
        ".github/workflows/os_tests.yml",
        "scripts/ci_run_tests.py",
        "scripts/ci_test_tiers.py",
        "src/wgsextract_cli/api/_platform_support.py",
        "src/wgsextract_cli/commands/_command_needs.py",
        "src/wgsextract_cli/commands/tools/_status.py",
        "src/wgsextract_cli/commands/_readiness.py",
        "src/wgsextract_cli/commands/reads/align.py",
        "src/wgsextract_cli/commands/dev/benchmark/machine.py",
        "src/wgsextract_cli/commands/call/imputation.py",
        "src/wgsextract_cli/api/_specs/call_clair3_onnx.py",
        "src/wgsextract_cli/api/_specs/tools_model_clair3_onnx.py",
        "src/wgsextract_cli/api/_specs/_clair3_onnx_common.py",
        "src/wgsextract_cli/commands/_clair3_onnx_common.py",
        "src/wgsextract_cli/commands/call/clair3_onnx.py",
        "src/wgsextract_cli/commands/tools/model_clair3_onnx.py",
        "src/wgsextract_cli/commands/tools/manage.py",
        "src/wgsextract_cli/commands/call/gatk.py",
        "src/wgsextract_cli/commands/call/freebayes.py",
        "src/wgsextract_cli/core/_managed_binary_paths.py",
        "src/wgsextract_cli/core/_resource_callers.py",
        "src/wgsextract_cli/core/dependencies.py",
        "src/wgsextract_cli/core/dependency_checks.py",
        "src/wgsextract_cli/core/gatk_engines.py",
        "src/wgsextract_cli/core/imputation_panel.py",
        "src/wgsextract_cli/core/imputed_vcf.py",
        "src/wgsextract_cli/core/issue_report/environment.py",
        "src/wgsextract_cli/core/managed_binaries.py",
        "src/wgsextract_cli/core/managed_binary_catalog.py",
        "src/wgsextract_cli/core/mimalloc.py",
        "src/wgsextract_cli/core/optional_tools.py",
        "src/wgsextract_cli/core/parabricks.py",
        "src/wgsextract_cli/core/pixi_tools.py",
        "src/wgsextract_cli/core/resources.py",
        "src/wgsextract_cli/core/runtime.py",
        "src/wgsextract_cli/core/tool_catalog.py",
        "src/wgsextract_cli/server/preflight_callers.py",
        "src/wgsextract_cli/server/preflight_yfull.py",
    }
)
ARM64_PLATFORM_PREFIXES = (
    "daemon/",
    "native/",
    "tests/fixtures/imputation_hg002/",
    ".github/actions/setup-pixi/",
    "src/wgsextract_cli/commands/alignment/",
    "src/wgsextract_cli/commands/call/clair3",
    "src/wgsextract_cli/commands/call/deepvariant",
    "src/wgsextract_cli/core/alignment/",
    "src/wgsextract_cli/core/native_",
)
ARM64_WINDOWS_ONLY_PREFIXES = ("packaging/windows/", "packaging/windows-arm64/")
ARM64_PLATFORM_TOKENS = (
    "mimalloc",
    "native_aligner",
    "native_deepvariant",
    "native_pairhmm",
    "native_support",
)


def arm64_platform_relevant(paths: list[str]) -> bool:
    """PR Linux ARM64 runs only for platform-relevant edits; full ARM64 stays nightly (#2292)."""
    for path in paths:
        if path.endswith(".md"):
            continue
        if path in ARM64_PLATFORM_FILES or path.startswith(ARM64_PLATFORM_PREFIXES):
            return True
        if path.startswith("packaging/") and not path.startswith(
            ARM64_WINDOWS_ONLY_PREFIXES
        ):
            return True
        lower = path.lower()
        if (
            ("arm64" in lower or "aarch64" in lower)
            and "windows_arm64" not in lower
            and "windows-arm64" not in lower
        ):
            return True
        if any(token in lower for token in ARM64_PLATFORM_TOKENS):
            return True
    return False


def macos_test_required(
    paths: list[str],
    selection: list[str] | str,
    *,
    repository: Path = ROOT,
    diff_relevant: bool = False,
) -> bool:
    """Decide native Mac coverage from affected tests, never a tier-expanded list."""
    if diff_relevant:
        return True
    dependents = (
        select_tests(paths, repository=repository, known_only=True)
        if selection == "all"
        else selection
    )
    return macos_platform_relevant(paths, dependents, repository=repository)


def macos_pr_test_selection(
    paths: list[str],
    selection: list[str] | str,
    *,
    repository: Path = ROOT,
    source_paths: list[str] | None = None,
) -> list[str]:
    """Keep native test files, changed platform-source dependents and fixed smoke."""
    targets = (
        sorted(selection_context(repository).tests)
        if selection == "all"
        else list(selection)
    )
    sources = sorted(
        set(source_paths or [])
        | {
            path
            for path in paths
            if macos_platform_relevant([path], [], repository=repository)
        }
    )
    dependents = (
        select_tests(sources, repository=repository, known_only=True) if sources else []
    )
    # A deleted source has no current import graph: do not invent a narrow closure.
    selected = (
        set(targets)
        if any(not (repository / path).is_file() for path in sources)
        else set(targets).intersection(dependents)
    )
    for target in targets:
        path = target.split("::", 1)[0]
        try:
            source = (repository / path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            selected.add(target)
            continue
        if MACOS_PATH.search(path) or macos_only_test(source, platform_guards=True):
            selected.add(target)
    selected.update(test for test in SMOKE_TESTS if target_exists(test, repository))
    if not selected:
        raise ValueError("Required macOS lane has no tests or available smoke files")
    return sorted(selected)


def os_selection(
    paths: list[str],
    selection: list[str] | str,
    *,
    cli: bool,
    repository: Path = ROOT,
    arm64_required: bool = False,
    macos_required: bool | None = None,
    macos_subset: bool = False,
    macos_sources: list[str] | None = None,
) -> dict[str, list[str] | str]:
    remote = bool(REMOTE_CERTIFICATION_INPUTS.intersection(paths))
    if cli:
        result: dict[str, list[str] | str] = {
            os: selection for os in OS_WORKFLOWS if os != "arm64"
        }
        if macos_required is None:
            macos_required = macos_test_required(
                paths, selection, repository=repository
            )
        if not macos_required:
            result["macos"] = []
        elif macos_subset:
            result["macos"] = macos_pr_test_selection(
                paths, selection, repository=repository, source_paths=macos_sources
            )
        needs_arm64 = (
            selection == "all"
            or arm64_required
            or arm64_platform_relevant(paths)
            or (isinstance(selection, list) and ARM64_IMPUTATION_TEST in selection)
        )
        if needs_arm64:
            result["arm64"] = selection
        else:
            result["arm64"] = (
                [REMOTE_CERTIFICATION_TEST]
                if remote and target_exists(REMOTE_CERTIFICATION_TEST, repository)
                else []
            )
        return result
    result = {}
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


def ci_test_targets(
    paths: list[str],
    *,
    repository: Path = ROOT,
    removed_ci_tests: frozenset[str] = frozenset(),
) -> list[str]:
    """Baseline policy checks plus actual CI script/action dependency readers."""
    selected = select_tests(
        [
            path
            for path in paths
            if ci_path(path, removed_ci_tests, repository=repository)
        ],
        repository=repository,
        removed_ci_tests=removed_ci_tests,
    )
    if isinstance(selected, str):
        return sorted(
            test
            for test in ci_policy_tests(repository)
            if target_exists(test, repository)
        )
    if any(
        path.startswith(("native/", "packaging/")) and not path.endswith(".md")
        for path in paths
    ) and target_exists(NATIVE_UPSTREAM_TEST, repository):
        selected = sorted({*selected, NATIVE_UPSTREAM_TEST})
    site_inputs = SITE_SOURCE_VALIDATORS | {"site_src/abbr.toml", "site_src/get.html"}
    if site_inputs.intersection(paths) and target_exists(SITE_SOURCE_TEST, repository):
        return sorted({*selected, SITE_SOURCE_TEST})
    return selected
