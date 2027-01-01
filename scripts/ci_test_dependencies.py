"""Conservative repository inputs referenced by the root pytest suite.

Collect imports, repository-relative literals, composed pathlib paths and globs
without importing or executing tests. Ambiguous fixture literals can select
extra tests; they must never suppress an actual repository dependency.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import sys
from collections import defaultdict
from collections.abc import Callable, Container, Iterator
from functools import cache
from pathlib import Path
from typing import TypeAlias

from scripts import ci_scan_cache
from scripts.ci_scan_cache import digest, validated
from scripts.ci_test_markers import has_test_marker

ROOT = Path(__file__).resolve().parents[1]
Value: TypeAlias = Path | str | None
IGNORED = {".git", ".pixi", "out", "tmp", "scratch", "__pycache__", "node_modules"}
DOCS_TEST_TARGETS = (
    "tests/test_site_references.py",
    "tests/test_cli_help.py",
    "tests/test_help_index.py",
    # Real Git/generator checks need only the same Python deps as freshness tests.
    "tests/test_regen.py",
    "tests/test_text_newlines.py",
    "tests/test_load_schema_guard.py",
    "tests/test_bump_version.py",
    "tests/test_update_site_release.py",
    "tests/test_release_notes.py",
    "tests/test_resource_licences.py",
    "tests/test_build_mockup_previews.py",
    "tests/test_ci_changes.py",
    "tests/test_ci_landing.py",
    "tests/test_ci_required.py",
    "tests/test_github_actions_policy.py",
    "tests/test_workflow_readiness.py",
    "tests/test_workflow_paths.py",
)
DOCS_TEST_MODULES = frozenset(
    target for target in DOCS_TEST_TARGETS if "::" not in target
)
GENERATED_DOCS = frozenset(
    {
        # Hand-written inputs to the generated site references.
        "docs/data/configuration-guide.md",
        "site_src/api.md",
        "site_src/certification.md",
        "site_src/cli.md",
        "site_src/commands.md",
        "site_src/configuration.md",
        "site_src/reference.md",
        # Source-of-truth licence register enforced offline by test_resource_licences.py.
        "docs/standards/resource-licences.md",
    }
)
SITE_SOURCE_VALIDATORS = frozenset(
    {
        "scripts/site_source_validation.py",
        "scripts/validate_site_sources.py",
    }
)
DOCS_TARGET_INPUTS = {
    "tests/test_site_references.py": (
        "src/wgsextract_cli/**",
        "scripts/build_site.py",
        "scripts/gen_api_docs.py",
        "scripts/gen_config_docs.py",
        "scripts/site_certification.py",
        "scripts/site_references.py",
        "scripts/site_markdown.py",
        "scripts/site_layout.py",
        "scripts/site_learn.py",
        "scripts/site_links.py",
        "docs/data/configuration-guide.md",
        "site_src/api.md",
        "site_src/certification.md",
        "site_src/cli.md",
        "site_src/commands.md",
        "site_src/configuration.md",
        "site_src/reference.md",
    ),
    "tests/test_cli_help.py": ("src/wgsextract_cli/**",),
    "tests/test_help_index.py": ("src/wgsextract_cli/**",),
    "tests/test_regen.py": (
        "scripts/regen*",
        "src/wgsextract_cli/cli/help_index.py",
        "src/wgsextract_cli/commands/_help_catalog/**",
        "scripts/gen_server_openapi.py",
        "scripts/gen_go_responses.py",
        "justfile",
    ),
    "tests/test_text_newlines.py": (
        "scripts/regen.py",
        "scripts/gen_output_schemas.py",
        "scripts/gen_report_schema.py",
        "scripts/gen_server_contracts.py",
        "scripts/gen_server_openapi.py",
    ),
    "tests/test_load_schema_guard.py": (),
    "tests/test_bump_version.py": (
        "scripts/bump_version*",
        "gui/scripts/bump-wgsextract-cli.py",
        "justfile",
    ),
    "tests/test_update_site_release.py": (
        "scripts/update_site_release.py",
        "site_src/get.html",
        "site_src/wgsextract.md",
    ),
    "tests/test_release_notes.py": (
        "scripts/release_notes.py",
        "scripts/maintainer_git.py",
    ),
    "tests/test_resource_licences.py": ("docs/standards/resource-licences.md",),
    "tests/test_build_mockup_previews.py": (
        "gui/mockups/**",
        "scripts/build_mockup_previews.py",
        "scripts/maintainer_git.py",
    ),
    "tests/test_ci_changes.py": (
        "scripts/ci_*.py",
        "scripts/pr_checks_ready.py",
        ".github/**",
        # fnmatchcase's * also matches /, including nested Python paths.
        "tests/*.py",
    ),
    "tests/test_github_actions_policy.py": (
        "scripts/ci_*.py",
        "scripts/validate_github_actions.py",
        ".github/**",
    ),
}
for _target in ("tests/test_ci_landing.py", "tests/test_ci_required.py"):
    DOCS_TARGET_INPUTS[_target] = DOCS_TARGET_INPUTS["tests/test_ci_changes.py"]
for _target in ("tests/test_workflow_readiness.py", "tests/test_workflow_paths.py"):
    DOCS_TARGET_INPUTS[_target] = DOCS_TARGET_INPUTS[
        "tests/test_github_actions_policy.py"
    ]
DOCS_ONLY_SCRIPTS = frozenset(
    {
        "scripts/gen_api_docs.py",
        "scripts/gen_config_docs.py",
        "scripts/site_certification.py",
        "scripts/site_references.py",
        "scripts/site_markdown.py",
        "scripts/site_layout.py",
        "scripts/site_learn.py",
        "scripts/site_links.py",
        "scripts/build_site.py",
        "scripts/regen.py",
        "scripts/bump_version.py",
        "scripts/update_site_release.py",
        "gui/scripts/bump-wgsextract-cli.py",
        "scripts/release_notes.py",
        "scripts/build_mockup_previews.py",
        "scripts/pr_checks_ready.py",
        "scripts/validate_github_actions.py",
        *SITE_SOURCE_VALIDATORS,
        "scripts/ci_optional_tools.py",
    }
)
EXPLICIT_TEST_INPUTS = {
    # Go resolves the launcher package's imports and module files outside its cwd.
    "daemon/internal/winjob/**": ("tests/native_python_launcher.py",),
    "daemon/go.mod": ("tests/native_python_launcher.py",),
    "daemon/go.sum": ("tests/native_python_launcher.py",),
    # The driver is imported inside Python source passed to a separate process.
    "scripts/longrun.py": ("tests/test_longrun.py",),
    "scripts/longrun_guards.py": ("tests/test_longrun.py",),
    # Keep subprocess builders and indirect parametrized fetch calls visible.
    "scripts/maintainer_files.py": (
        "tests/test_build_reference_bootstrap.py",
        "tests/test_build_yfull_tree.py",
        "tests/test_maintainer_downloads.py",
        "tests/test_ystr.py",
    ),
    "scripts/maintainer_git.py": (
        "tests/test_build_yfull_tree.py",
        "tests/test_ci_changes.py",
        "tests/test_test_smells.py",
    ),
    # Loaded indirectly via Node from tests/mockup_store_checks.cjs.
    "tests/mockup_xss_fixture.html": ("tests/test_mockup_hosted_storage.py",),
    "tests/mockup_xss_fixture.js": ("tests/test_mockup_hosted_storage.py",),
    # The read-set regression executes the app -> npm -> Node test chain (#3271).
    "gui/tools/tasks.py": ("tests/test_workflow_paths.py",),
    "gui/tools/precheck.py": ("tests/test_workflow_paths.py",),
    "gui/next/scripts/run-unit-tests.mjs": ("tests/test_workflow_paths.py",),
    "gui/app/scripts/node-test-runtime.json": ("tests/test_workflow_paths.py",),
    "gui/app/scripts/test-workers.mjs": ("tests/test_workflow_paths.py",),
    # Also enforce --test-timeout on gui/next test scripts (#2762).
    "gui/next/package.json": (
        "tests/test_ci_test_timeouts.py",
        "tests/test_workflow_paths.py",
    ),
}

# Packaged JSON Schemas are generated data. Their committed copies are read by
# these scripts (generator --check and the output-contract check) and, at run
# time, only by the load_schema() helpers, which only tests call. test_inputs
# adds the tests that call load_schema() or name a schema file.
SCHEMA_INPUTS = "src/wgsextract_cli/assets/schemas/*.json"
SCHEMA_SCRIPT_READERS = (
    "scripts/gen_output_schemas.py",
    "scripts/gen_report_schema.py",
    "scripts/gen_server_contracts.py",
    "scripts/gen_go_responses.py",
    "scripts/output_contracts.py",
    "scripts/regen.py",
)
SCHEMA_LOADER = "load_schema"

# Packaged runtime data files whose committed Python readers are enforced by
# tests/test_load_schema_guard.py (#2292). Changes select every test reaching
# these readers (plus direct test_inputs) instead of failing open to 'all'.
PACKAGED_ASSET_READERS: dict[str, tuple[str, ...]] = {
    "src/wgsextract_cli/assets/reference/seed_genomes.csv": (
        "src/wgsextract_cli/core/ref_library/catalog.py",
        "src/wgsextract_cli/core/issue_report/runs.py",
        "scripts/data_catalog.py",
        "scripts/gen_reference_ncounts.py",
        "scripts/mirror_reference_genomes.py",
        "scripts/reference_signatures.py",
    ),
    "src/wgsextract_cli/assets/reference/reference_ncounts.tsv": (
        "src/wgsextract_cli/core/ref_library/ncount_table.py",
        "scripts/gen_reference_ncounts.py",
    ),
    "src/wgsextract_cli/assets/resource_terms/rights.json": (
        "src/wgsextract_cli/core/ref_library/catalog.py",
        "scripts/refresh_lineage_trees.py",
    ),
    "src/wgsextract_cli/assets/resource_mirrors.json": (
        "src/wgsextract_cli/core/_resource_mirror_catalog.py",
        "src/wgsextract_cli/core/resource_mirrors.py",
        "scripts/check_remote_resources.py",
        "scripts/mirror_download_resources.py",
    ),
    "src/wgsextract_cli/assets/prebuilt_indexes.json": (
        "src/wgsextract_cli/core/prebuilt_indexes.py",
        "scripts/build_prebuilt_indexes.py",
    ),
    "src/wgsextract_cli/ydna/yleaf_native/trees.json": (
        "src/wgsextract_cli/ydna/yleaf_native/trees.py",
        "scripts/build_y_polarity.py",
        "scripts/build_yfull_tree.py",
        "scripts/check_lineage_trees.py",
    ),
    "src/wgsextract_cli/ydna/yleaf_native/data_manifest.json": (
        "src/wgsextract_cli/ydna/yleaf_native/data.py",
        "scripts/sync_yleaf.py",
    ),
    "src/wgsextract_cli/core/haplogrep_trees.json": (
        "src/wgsextract_cli/core/haplogrep_trees.py",
        "scripts/check_lineage_trees.py",
    ),
}

# Repository-root tool configuration that pytest neither imports nor loads;
# dev_setup.yml exercises the justfile and pre-commit setup. The CLI suite
# needs only the root tests that read these files.
TOOL_CONFIG_READERS: dict[str, tuple[str, ...]] = {
    ".claude/launch.json": (),
    ".coderabbit.yaml": (),
    ".devcontainer/devcontainer.json": (),
    ".git-blame-ignore-revs": (),
    ".greptile/config.json": (),
    # The agent-text hook test reads the pre-commit config via an imported ROOT.
    ".pre-commit-config.yaml": ("tests/test_check_agent_text.py",),
    ".shellcheckrc": (),
    ".vscode/extensions.json": (),
    ".vscode/settings.json": (),
    # The retired-command scan parses the justfile as a CLI caller.
    "justfile": ("tests/test_command_renames.py",),
}


def schema_path(path: str) -> bool:
    return fnmatch.fnmatchcase(path, SCHEMA_INPUTS)


def gui_python_readers(path: str, inputs: dict[str, frozenset[str]]) -> set[str]:
    """Root tests that load Python from the changed file's gui/ area.

    Root tests load gui scripts by path, and a script imports neighbours from
    its own directory tree, so a change selects the readers of every Python
    file or wildcard path recorded in the same top-level gui/ directory.
    """
    parts = path.split("/")
    area = "/".join(parts[:2]) + "/" if len(parts) > 2 else "gui/"
    return {
        test
        for key, tests in inputs.items()
        if key.startswith(area) and key.endswith((".py", "*"))
        for test in tests
    }


# These tests scan source trees, including modules that nothing imports.
# fnmatchcase's * also matches /, so these patterns cover nested modules.
STRUCTURAL_TEST_INPUTS = {
    "src/wgsextract_cli/api/*.py": ("tests/test_import_layers.py",),
    "src/wgsextract_cli/cli/*.py": ("tests/test_import_layers.py",),
    "src/wgsextract_cli/commands/*.py": ("tests/test_import_layers.py",),
    "src/wgsextract_cli/core/*.py": ("tests/test_import_layers.py",),
    "src/wgsextract_cli/server/*.py": ("tests/test_import_layers.py",),
    "src/wgsextract_cli/main.py": ("tests/test_import_layers.py",),
    "src/wgsextract_cli/*.py": (
        "tests/test_text_newlines.py",
        "tests/test_load_schema_guard.py",
    ),
    "scripts/*.py": ("tests/test_load_schema_guard.py",),
}


def target_exists(target: str, repository: Path) -> bool:
    return (repository / target.split("::", 1)[0]).is_file()


def repository_guard_targets(paths: list[str], *, repository: Path = ROOT) -> list[str]:
    """Repository-wide scans run for any change."""
    if not paths:
        return []
    return sorted(marked_test_modules(repository.resolve(), "REPOSITORY_GUARD"))


def structural_test_targets(paths: list[str], *, repository: Path = ROOT) -> set[str]:
    """Find source guards for the bounded merge-group smoke suite."""
    return {
        test
        for pattern, tests in STRUCTURAL_TEST_INPUTS.items()
        for test in tests
        if target_exists(test, repository)
        and (test in paths or any(fnmatch.fnmatchcase(path, pattern) for path in paths))
    }


def is_test_filename(name: str) -> bool:
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def test_module_paths(root: Path) -> Iterator[Path]:
    return (
        path
        for path in (root / "tests").rglob("*.py")
        if is_test_filename(path.name) and path.is_file()
    )


@cache
def marked_test_modules(root: Path, marker: str) -> frozenset[str]:
    return frozenset(
        test.relative_to(root).as_posix()
        for test in test_module_paths(root)
        if has_test_marker(test.read_bytes(), marker)
    )


@cache
def present_docs_test_targets(root: Path) -> tuple[str, ...]:
    """``DOCS_TEST_TARGETS`` in this checkout, cached per root like ``test_inputs``."""
    return tuple(target for target in DOCS_TEST_TARGETS if target_exists(target, root))


def docs_test_targets(
    paths: list[str], *, cli: bool = False, repository: Path = ROOT
) -> list[str]:
    """Select light checks; a full CLI lane already collects all these tests."""
    if cli:
        return []
    guards = repository_guard_targets(paths, repository=repository)
    present = present_docs_test_targets(repository.resolve())
    if not present:
        return guards
    selected = set()
    inputs = test_inputs(repository)
    for path in paths:
        generated = path in GENERATED_DOCS
        if path.endswith(".md") and not generated:
            continue
        # Literal reads complement the declared transitive inputs. Inferred
        # fixture globs (e.g. f"scripts/{generator}") are too broad for this lane.
        readers = inputs.get(path, frozenset())
        for target in present:
            module = target.split("::")[0]
            # Routing/policy fixtures mention arbitrary paths rather than reading them.
            discovered = (
                not generated
                and module in readers
                and module
                not in {
                    "tests/test_ci_changes.py",
                    "tests/test_ci_landing.py",
                    "tests/test_ci_required.py",
                    "tests/test_github_actions_policy.py",
                    "tests/test_workflow_readiness.py",
                    "tests/test_workflow_paths.py",
                    "tests/test_api.py",
                }
            )
            if (
                path == module
                or discovered
                or any(
                    fnmatch.fnmatchcase(path, pattern)
                    for pattern in DOCS_TARGET_INPUTS[target]
                )
            ):
                selected.add(target)
    return [target for target in present if target in selected] + guards


def _stays_within(root: Path, base: Path, relative: Path) -> bool:
    """Whether joining ``relative`` onto a path under ``root`` never escapes ``root``."""
    depth = len(Path(os.path.normpath(base)).relative_to(root).parts)
    for part in relative.parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                return False
        elif part not in {"", "."}:
            depth += 1
    return True


class TestInputs:
    def __init__(
        self,
        root: Path,
        test: Path,
        tree: ast.Module,
        top_directories: Container[str],
        probes: dict[str, bool] | None = None,
    ) -> None:
        self.root = root
        self.test = test
        self.top_directories = top_directories
        self.probes = probes
        self.bindings = {
            target.id: node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        self.bindings.update(
            {
                node.target.id: node.value
                for node in tree.body
                if isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            }
        )
        self.path_names = {"Path", "PosixPath", "PurePath"} | {
            alias.asname or alias.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == "pathlib"
            for alias in node.names
            if alias.name in {"Path", "PosixPath", "PurePath"}
        }

    def _record_root(self) -> None:
        if self.probes is not None:
            self.probes[f"r:{self.root}"] = True

    def _join(
        self,
        base: Path,
        base_anchored: bool,
        right: str | Path,
        right_anchored: bool,
    ) -> tuple[Path, bool]:
        right_path = Path(right)
        result = base / right
        if right_path.is_absolute():
            return result, right_anchored
        if right_path.anchor:
            if base_anchored:
                self._record_root()
            return result, False
        if not base_anchored:
            return result, False
        if _stays_within(self.root, base, right_path):
            return result, True
        self._record_root()
        return result, False

    def eval_value(
        self, node: ast.AST, seen: frozenset[str] = frozenset()
    ) -> tuple[Value, bool]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value, False
        if isinstance(node, ast.JoinedStr):
            return (
                "".join(
                    part.value
                    if isinstance(part, ast.Constant) and isinstance(part.value, str)
                    else "*"
                    for part in node.values
                ),
                False,
            )
        if isinstance(node, ast.Name):
            if node.id == "__file__":
                return str(self.test), True
            if node.id in self.bindings and node.id not in seen:
                return self.eval_value(self.bindings[node.id], seen | {node.id})
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, left_anchored = self.eval_value(node.left, seen)
            right, right_anchored = self.eval_value(node.right, seen)
            if isinstance(left, Path) and isinstance(right, (str, Path)):
                return self._join(left, left_anchored, right, right_anchored)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            base, anchored = self.eval_value(node.value, seen)
            if isinstance(base, Path):
                result = base.parent
                if anchored and (
                    base == self.root or not result.is_relative_to(self.root)
                ):
                    self._record_root()
                    return result, False
                return result, anchored
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, int)
        ):
            base, anchored = self.eval_value(node.value.value, seen)
            if isinstance(base, Path):
                index = node.slice.value
                if anchored:
                    if 0 <= index < len(base.parents) and base.parents[
                        index
                    ].is_relative_to(self.root):
                        return base.parents[index], True
                    self._record_root()
                    if -len(base.parents) <= index < len(base.parents):
                        return base.parents[index], False
                    return None, False
                if -len(base.parents) <= index < len(base.parents):
                    return base.parents[index], False
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id in self.path_names
                and len(node.args) == 1
            ):
                value, anchored = self.eval_value(node.args[0], seen)
                if isinstance(value, (str, Path)):
                    path = Path(value)
                    if path.is_absolute():
                        return path, anchored
                    # Tests change cwd into temporary directories. Do not
                    # reinterpret Path(".")/temporary globs as repository I/O.
                    first = path.parts[0] if path.parts else ""
                    if (
                        first not in {"", ".", ".."}
                        and not any(char in str(path) for char in "*?[")
                        and (path.suffix or first in self.top_directories)
                    ):
                        return self._join(self.root, True, path, False)
            if isinstance(node.func, ast.Attribute):
                base, anchored = self.eval_value(node.func.value, seen)
                if isinstance(base, Path):
                    if node.func.attr == "resolve":
                        return base, anchored
                    if node.func.attr in {"glob", "rglob", "joinpath"}:
                        evaluated = [self.eval_value(arg, seen) for arg in node.args]
                        if all(isinstance(part, str) for part, _ in evaluated):
                            result, result_anchored = base, anchored
                            if node.func.attr == "rglob":
                                result, result_anchored = self._join(
                                    result, result_anchored, "**", False
                                )
                            for part, part_anchored in evaluated:
                                assert isinstance(part, str)
                                result, result_anchored = self._join(
                                    result, result_anchored, part, part_anchored
                                )
                            return result, result_anchored
                        if node.func.attr in {"glob", "rglob"}:
                            return self._join(base, anchored, "**", False)
        return None, False

    def value(self, node: ast.AST, seen: frozenset[str] = frozenset()) -> Value:
        return self.eval_value(node, seen)[0]


def _probe(root: Path, top_directories: frozenset[str], query: str) -> bool:
    """Answer a recorded filesystem or path query: 'd:' is_dir, 'f:' is_file
    under ``root``, 't:' whether a name is a top-level folder, 'c:' whether an
    external path is contained in ``root``, and 'r:' whether ``root`` matches a
    recorded checkout path."""
    kind, name = query[0], query[2:]
    if kind == "t":
        return name in top_directories
    if kind == "c":
        return Path(name).is_relative_to(root)
    if kind == "r":
        return str(root) == name
    path = root / name
    return path.is_dir() if kind == "d" else path.is_file()


class _RecordedTopDirectories:
    """Top-level folder names that record each membership question."""

    def __init__(self, names: frozenset[str], probes: dict[str, bool]) -> None:
        self.names = names
        self.probes = probes

    def __contains__(self, name: object) -> bool:
        answer = name in self.names
        if isinstance(name, str):
            self.probes["t:" + name] = answer
        return answer


_INPUT_SCANNER = digest(
    Path(__file__).read_bytes(), sys.version.encode(), sys.platform.encode()
).encode()


def _input_key(root: Path, test: Path, source: bytes) -> str:
    return digest(_INPUT_SCANNER, test.relative_to(root).as_posix().encode(), source)


def _input_references(root: Path, sources: dict[Path, bytes]) -> dict[str, set[str]]:
    # Match path prefixes by name: statting root / prefix would follow
    # drive-like text such as "E: failed" off the repository on Windows.
    # Generated folders may be absent in a fresh checkout. Recognize their
    # names either way: record() ignores paths inside them after normalization,
    # but must retain genuine reads such as out/../src through those names.
    top_directories = frozenset(
        child.name for child in root.iterdir() if child.is_dir()
    ).union(IGNORED)

    # Many files ask about the same imports. Share answers, not probe sets:
    # each file must validate every filesystem question on which it depends.
    @cache
    def answer(query: str) -> bool:
        return _probe(root, top_directories, query)

    if ci_scan_cache.DIRECTORY is None:
        return _scan_test_inputs(root, top_directories, sources, {}, answer)

    def paths_for(test: Path, source: bytes) -> list[str]:
        def build() -> tuple[list[str], dict[str, bool]]:
            probes: dict[str, bool] = {}
            recorded = _RecordedTopDirectories(top_directories, probes)
            found = _scan_test_inputs(root, recorded, {test: source}, probes, answer)
            return sorted(found), probes

        key = _input_key(root, test, source)
        return validated("test-inputs", key, build, answer)

    references: defaultdict[str, set[str]] = defaultdict(set)
    for test, source in sources.items():
        reader = test.relative_to(root).as_posix()
        for path in paths_for(test, source):
            references[path].add(reader)
    return references


@cache
def test_inputs(root: Path = ROOT) -> dict[str, frozenset[str]]:
    """Map repository paths/globs to the test modules that reference them."""
    root = root.resolve()
    tests = sorted((root / "tests").rglob("*.py"))
    found = _input_references(root, {test: test.read_bytes() for test in tests})
    # Declared readers depend on which tests still exist, not on any one source.
    for declarations in (
        EXPLICIT_TEST_INPUTS,
        STRUCTURAL_TEST_INPUTS,
        TOOL_CONFIG_READERS,
    ):
        for relative, readers in declarations.items():
            for reader in readers:
                if (root / reader).is_file():
                    found.setdefault(relative, set()).add(reader)
    return {path: frozenset(readers) for path, readers in found.items()}


def _scan_test_inputs(
    root: Path,
    top_directories: Container[str],
    sources: dict[Path, bytes],
    probes: dict[str, bool],
    answer: Callable[[str], bool],
) -> dict[str, set[str]]:
    """Scan test sources, recording each filesystem query in ``probes``."""
    prefix = os.path.join(root, "")

    def ask(kind: str, path: Path) -> bool:
        text = str(path)
        # A lexical relative path, as Path.relative_to gives, but cheaper.
        if text.startswith(prefix):
            query = f"{kind}:{text[len(prefix) :].replace(os.sep, '/')}"
        else:  # e.g. root.with_suffix(".py") for `from . import x`
            query = f"{kind}:{'.' if text == str(root) else text}"
        if query not in probes:
            probes[query] = answer(query)
        return probes[query]

    def is_dir(path: Path) -> bool:
        return ask("d", path)

    def is_file(path: Path) -> bool:
        return ask("f", path)

    references: defaultdict[str, set[str]] = defaultdict(set)

    def record(
        path: Path,
        reader: str,
        *,
        directory: bool = True,
        files_only: bool = False,
        anchored: bool = True,
    ) -> None:
        path = Path(os.path.normpath(path))
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            if not anchored:
                probes[f"c:{path}"] = False
            return
        if not anchored:
            probes[f"r:{root}"] = True
        if relative == "." or relative.split("/")[0] in IGNORED:
            return
        # Directory anchors are not reads; calls/globs capture directories
        # passed to readers, including copytree helpers.
        if files_only and is_dir(path):
            return
        references[relative].add(reader)
        if directory and (is_dir(path) or not path.suffix):
            references[f"{relative}/**"].add(reader)

    for test, source in sources.items():
        # As Path.read_text: UTF-8 with universal newlines.
        text = source.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        tree = ast.parse(text, filename=str(test))
        reader = test.relative_to(root).as_posix()
        resolver = TestInputs(root, test, tree, top_directories, probes)
        nested_div: set[ast.AST] = set()
        stack: list[ast.AST] = [tree]
        ast_cls = ast.AST
        list_cls = list
        while stack:
            node = stack.pop()
            d = node.__dict__
            for field in node._fields:
                field_val = d.get(field)
                if isinstance(field_val, ast_cls):
                    stack.append(field_val)
                elif isinstance(field_val, list_cls):
                    for item in field_val:
                        if isinstance(item, ast_cls):
                            stack.append(item)
            literal: str | None = None
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literal = node.value
            elif isinstance(node, ast.JoinedStr):
                literal = "".join(
                    part.value
                    if isinstance(part, ast.Constant) and isinstance(part.value, str)
                    else "*"
                    for part in node.values
                )
            if literal and "/" in literal and "\n" not in literal:
                stripped = literal.removeprefix("./")
                first = stripped.split("/")[0]
                if first in top_directories:
                    literal_path = Path(stripped)
                    stays = not literal_path.anchor and _stays_within(
                        root, root, literal_path
                    )
                    if not stays:
                        probes[f"r:{root}"] = True
                    record(root / stripped, reader, anchored=stays)
            # Package-relative resource paths and composed file names.
            if literal and (
                "assets/schemas/" in literal or literal.endswith(".schema.json")
            ):
                references[SCHEMA_INPUTS].add(reader)

            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if isinstance(node.left, ast.BinOp) and isinstance(
                    node.left.op, ast.Div
                ):
                    nested_div.add(node.left)
                if isinstance(node.right, ast.BinOp) and isinstance(
                    node.right.op, ast.Div
                ):
                    nested_div.add(node.right)
                if node in nested_div:
                    continue
                value, anchored = resolver.eval_value(node)
                if isinstance(value, Path):
                    record(value, reader, files_only=True, anchored=anchored)
            elif isinstance(node, ast.Call):
                function = node.func
                if (
                    isinstance(function, ast.Name) and function.id == SCHEMA_LOADER
                ) or (
                    isinstance(function, ast.Attribute)
                    and function.attr == SCHEMA_LOADER
                ):
                    references[SCHEMA_INPUTS].add(reader)
                value, anchored = resolver.eval_value(node)
                if isinstance(value, Path):
                    record(value, reader, files_only=True, anchored=anchored)
                for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                    value, anchored = resolver.eval_value(arg)
                    if isinstance(value, Path):
                        record(value, reader, anchored=anchored)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                bases: tuple[Path, ...] = (root, root / "src", test.parent)
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                else:
                    prefix_module = node.module or ""
                    modules = [
                        prefix_module,
                        *(
                            f"{prefix_module}.{alias.name}".lstrip(".")
                            for alias in node.names
                        ),
                    ]
                    if node.level:
                        package = test.parent
                        for _ in range(node.level - 1):
                            package = package.parent
                        bases = (package,)
                for module in modules:
                    for base in bases:
                        candidate = base / module.replace(".", "/")
                        for path in (
                            candidate.with_suffix(".py"),
                            candidate / "__init__.py",
                        ):
                            if str(path).startswith(prefix) and is_file(path):
                                record(path, reader)
    return references
