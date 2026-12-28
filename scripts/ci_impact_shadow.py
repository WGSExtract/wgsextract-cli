"""Compute Linux symbol test selection from nightly coverage observations."""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import json
import platform
import subprocess
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, TypedDict

from scripts.ci_impact_diff import ImpactDiff, git_blob
from scripts.ci_impact_observations import SCHEMA
from scripts.ci_impact_observations import SOURCE as SOURCE
from scripts.ci_impact_scopes import (
    ChangedScopes,
    changed_scopes,
    decisive_module_scope,
    module_contract_tests,
    module_scopes,
    symbol_candidates,
)
from scripts.ci_impact_static import (
    StaticUsers,
    binding_readers,
    changed_import_bindings,
    initialization_reads,
    tracked_python,
)
from scripts.ci_impact_symbols import SYMBOL_CONTRACTS, symbol_delta
from scripts.ci_run_tests import test_targets
from scripts.ci_select_tests import ci_path, ci_policy_tests
from scripts.ci_test_dependencies import (
    EXPLICIT_TEST_INPUTS,
    TOOL_CONFIG_READERS,
    docs_test_targets,
    gui_python_readers,
    is_test_filename,
    test_inputs,
)

LOCKS = {"pixi.toml", "pixi.lock", "pyproject.toml"}
NON_CLI_AREAS = ("gui/", "native/", "site/", "site_src/")


def _modeled_non_cli_path(path: str) -> bool:
    """Paths handled outside Python symbol coverage when no root test reads them."""
    if path.endswith(".md") or path in TOOL_CONFIG_READERS:
        return True
    if path.startswith("gui/"):
        return True
    return not path.endswith(".py") and path.startswith(NON_CLI_AREAS)


class GateDecision(TypedDict):
    mode: str
    selection: Literal["all"] | list[str]


def parse_selection(value: object) -> Literal["all"] | list[str]:
    if value == "all":
        return "all"
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError("selection must be 'all' or a JSON array of test paths")


def fresh_observations(root: Path, manifest: dict[str, Any]) -> bool:
    recorded = manifest.get("recorded_at")
    try:
        if recorded is None:
            recorded = subprocess.check_output(
                ["git", "show", "-s", "--format=%cI", manifest["source_sha"]],
                cwd=root,
                text=True,
                encoding="utf-8",
            ).strip()
        age = datetime.now(timezone.utc) - datetime.fromisoformat(recorded)
    except (ValueError, TypeError, subprocess.CalledProcessError):
        return False
    return timedelta(minutes=-5) <= age <= timedelta(hours=48)


def observation_map(
    root: Path, file: Path, base: str
) -> tuple[dict[str, Any], str | None]:
    if not file.is_file():
        return {}, "No trusted Linux observation map available."
    try:
        with gzip.open(file, "rt", encoding="utf-8") as stream:
            data = json.load(stream)
        meta = data["manifest"]
        sha = meta["source_sha"]
        if (
            meta["schema"] != SCHEMA
            or meta["platform"] != "Linux"
            or meta["machine"] != "x86_64"
            or meta["profile"] != "ubuntu-x64/all/skip-independent=false"
            or meta["python"] != platform.python_version()
            or meta["run_id"] < 1
            or meta["attempt"] < 1
            or not data["observed_tests"]
            or len(sha) != 40
            or any(c not in "0123456789abcdef" for c in sha)
        ):
            raise ValueError
        ancestry = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, base],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if ancestry.returncode:
            return {}, "Observation SHA is outside the available tested-base history."
        lock = hashlib.sha256(git_blob(root, base, "pixi.lock")).hexdigest()
        if meta["lock_sha256"] != lock:
            return {}, "Observation map and tested base use different Pixi locks."
        if not all(
            isinstance(data.get(key), dict)
            for key in ("modules", "functions", "symbol_reads", "seconds")
        ):
            raise ValueError
        return data, None
    except (
        zlib.error,
        EOFError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.CalledProcessError,
    ):
        return {}, "Invalid or incomplete Linux observation map."


def compute(
    root: Path,
    diff: ImpactDiff,
    tests: set[str],
    evidence: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, set[str]], list[str]]:
    reasons: dict[str, set[str]] = defaultdict(set)
    paths = {path for row in diff.changes for path in (row.before, row.after) if path}
    try:
        resources = test_inputs(root)
    except (SyntaxError, UnicodeError, OSError) as error:
        filename = error.filename if isinstance(error, (SyntaxError, OSError)) else None
        path = (
            Path(filename).relative_to(root).as_posix()
            if filename and Path(filename).is_relative_to(root)
            else "test input scan"
        )
        reasons[path].add("unavailable-static-input-scan")
        return {"symbol": sorted(tests)}, reasons, [path]
    shared = {
        t.split("::", 1)[0] for t in docs_test_targets(sorted(paths), repository=root)
    }
    observed_calls: set[str] = set()
    scopes = {}
    module_users = {}
    symbol_users = {}
    unmodeled = []
    old_users: StaticUsers | None = None
    new_users: StaticUsers | None = None

    def static_users() -> tuple[StaticUsers, StaticUsers]:
        nonlocal old_users, new_users
        if old_users is None:
            old_users = StaticUsers(root, diff.base)
            new_users = (
                old_users if diff.head == diff.base else StaticUsers(root, diff.head)
            )
        assert new_users is not None
        return old_users, new_users

    policy_tests = ci_policy_tests(root)
    for path in sorted(paths):
        if path in LOCKS or path in {"conftest.py", "tests/conftest.py"}:
            reasons[path].add("universal-interpreter-or-root-pytest")
        if path.endswith(".py") and path.startswith(
            (SOURCE + "commands/", SOURCE + "cli/")
        ):
            shared.add("tests/test_command_needs.py")
            reasons[path].add("registered-command-tool-contract")
        if path in tests:
            shared.add(path)
            reasons[path].add("changed-test")
        is_ci = ci_path(path, repository=root)
        if is_ci:
            shared.update(policy_tests)
            reasons[path].add("ci-policy")
        readers = {
            test
            for pattern, owners in resources.items()
            if path == pattern or fnmatch.fnmatchcase(path, pattern)
            for test in owners
            if is_ci
            or test not in policy_tests
            or test in EXPLICIT_TEST_INPUTS.get(path, ())
            or test in TOOL_CONFIG_READERS.get(path, ())
        }
        tracked_python_path = path.endswith(".py") and path.startswith(
            (SOURCE, "tests/")
        )
        if path.startswith("gui/") and path.endswith(".py"):
            readers.update(
                test
                for test in gui_python_readers(path, resources)
                if is_ci or test not in policy_tests
            )
        if readers:
            shared.update(readers)
            if not tracked_python_path:
                old_index, new_index = static_users()
                for reader in readers:
                    shared.update(old_index.reader_importers(reader, tests))
                    shared.update(new_index.reader_importers(reader, tests))
            reasons[path].add("declared-or-static-input-readers")
    if any("universal-interpreter-or-root-pytest" in r for r in reasons.values()):
        return {"symbol": sorted(tests)}, reasons, []
    modules: dict[str, list[str]] = evidence.get("modules", {})
    functions: dict[str, dict[str, list[str]]] = evidence.get("functions", {})
    readers_by_symbol: dict[str, dict[str, list[str]]] = evidence.get(
        "symbol_reads", {}
    )
    for change in diff.changes:
        sides = tuple(dict.fromkeys(p for p in (change.before, change.after) if p))
        tracked_side = any(
            p.endswith(".py") and p.startswith((SOURCE, "tests/")) for p in sides
        )
        if not tracked_side:
            for side in sides:
                if not reasons[side]:
                    if _modeled_non_cli_path(side):
                        reasons[side].add("non-cli-area")
                    else:
                        unmodeled.append(side)
            continue
        source = change.after or change.before
        assert source is not None
        if source in tests and (change.before is None or change.before == source):
            continue
        old_users, new_users = static_users()
        trees = [
            (p, sha, index)
            for p, sha, index in (
                (change.before, diff.base, old_users),
                (change.after, diff.head, new_users),
            )
            if p
        ]
        importers = set().union(
            *(index.historical_importers(p, tests) for p, _, index in trees)
        )
        seen_in_module = set().union(*(set(modules.get(p, ())) for p, _, _ in trees))
        if change.status != "M" or not source.startswith(SOURCE):
            if any(
                p.startswith(SOURCE) and p.endswith("/__init__.py") for p, _, _ in trees
            ):
                reasons[source].add(
                    "universal-package-initializer-added-removed-or-moved"
                )
                return {"symbol": sorted(tests)}, reasons, []
            shared.update(importers | seen_in_module)
            fixture = source.startswith("tests/") and source.endswith("/conftest.py")
            if fixture:
                shared.update(
                    t for t in tests if t.startswith(source.rpartition("/")[0] + "/")
                )
            reasons[source].add("historical-importers-or-fixture-scope")
            if not (
                importers
                or seen_in_module
                or fixture
                or "declared-or-static-input-readers" in reasons[source]
            ):
                unmodeled.append(source)
            continue
        try:
            before, after = (git_blob(root, sha, p) for p, sha, _ in trees)
            before_scopes, after_scopes = module_scopes(before), module_scopes(after)
            change_scope = changed_scopes(before_scopes, after_scopes)
            delta = symbol_delta(
                before, after, package_init=source.endswith("/__init__.py")
            )
        except (SyntaxError, ValueError):
            unmodeled.append(source)
            continue
        if source.endswith("/__init__.py") and (
            change_scope.initialization or delta.broad
        ):
            reasons[source].add("universal-package-initialization")
            return (
                {"symbol": sorted(tests)},
                reasons,
                sorted(set(unmodeled)),
            )
        if delta.broad and not change_scope.initialization:
            change_scope = ChangedScopes(True, change_scope.functions)
        scopes[source] = change_scope
        contracts = module_contract_tests(source, tests, SYMBOL_CONTRACTS)
        if (change_scope.initialization or change_scope.functions) and not (
            importers or seen_in_module or contracts
        ):
            unmodeled.append(source)
        for fn in sorted(change_scope.functions):
            callers = set(functions.get(source, {}).get(fn, ()))
            name = fn.rsplit(".", 1)[-1]
            if not callers or fn not in before_scopes.functions:
                shared.update(importers | contracts)
                for p, _, index in trees:
                    shared.update(index.symbol_users(p, {name}, tests, functions))
                reasons[source].add("unobserved-function-static-callers")
            else:
                reasons[source].add("observed-function")
            observed_calls.update(callers)
        legacy_module = decisive_module_scope(
            before, after, before_scopes, after_scopes
        )
        if change_scope.initialization or legacy_module:
            module_users[source] = importers | seen_in_module | contracts
            reasons[source].add("decisive-module-users")
        if change_scope.initialization:
            reasons[source].add("module-initialization-users")
            if not delta.broad and (delta.imports or delta.symbols):
                scoped = set(contracts)
                if delta.imports:
                    reasons[source].add("eager-import-smoke")
                    bindings = changed_import_bindings(before, after)
                    if "*" in bindings or any(
                        initialization_reads(blob, bindings) for blob in (before, after)
                    ):
                        scoped.update(module_users[source])
                        reasons[source].add("import-binding-initialization-users")
                    else:
                        affected = binding_readers(before, bindings) | binding_readers(
                            after, bindings
                        )
                        for fn, users in functions.get(source, {}).items():
                            if fn.rsplit(".", 1)[-1] in affected:
                                scoped.update(users)
                        for name in bindings:
                            scoped.update(
                                readers_by_symbol.get(source, {}).get(name, ())
                            )
                        for p, _, index in trees:
                            scoped.update(
                                index.symbol_users(
                                    p, affected | bindings, tests, functions
                                )
                            )
                        if affected:
                            reasons[source].add("changed-import-binding-callers")
                            if not scoped - contracts:
                                scoped.update(module_users[source])
                if delta.symbols:
                    reasons[source].add("structural-symbol-users")
                    if any(
                        initialization_reads(blob, delta.symbols)
                        for blob in (before, after)
                    ):
                        scoped.update(module_users[source])
                        reasons[source].add("derived-symbol-initialization-users")
                    for fn, users in functions.get(source, {}).items():
                        if fn.split(".", 1)[0] in delta.symbols:
                            scoped.update(users)
                    for name in delta.symbols:
                        scoped.update(readers_by_symbol.get(source, {}).get(name, ()))
                    for p, _, index in trees:
                        scoped.update(
                            index.symbol_users(p, delta.symbols, tests, functions)
                        )
                symbol_users[source] = scoped
        elif legacy_module:
            symbol_users[source] = contracts
        if contracts:
            shared.update(contracts)
    candidates = {
        "symbol": symbol_candidates(
            shared | observed_calls,
            module_users,
            scopes,
            tests,
            SYMBOL_CONTRACTS,
            symbol_users,
        )
    }
    return candidates, reasons, sorted(set(unmodeled))


def lane_tests(root: Path, head: str) -> set[str]:
    return set(
        test_targets(
            json.dumps(
                sorted(
                    path
                    for path in tracked_python(root, head)
                    if path.startswith("tests/") and is_test_filename(Path(path).name)
                )
            )
        )
        or ()
    )
