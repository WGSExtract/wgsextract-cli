"""Plan only the authoritative regular Linux pytest selection."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import tomllib

from scripts.ci_impact_diff import ChangedPath, ImpactDiff, git_blob, impact_diff
from scripts.ci_impact_scopes import changed_scopes, module_scopes
from scripts.ci_impact_shadow import (
    LOCKS,
    SOURCE,
    GateDecision,
    compute,
    fresh_observations,
    lane_tests,
    observation_map,
    parse_selection,
)
from scripts.ci_impact_static import module_name, parse_python, tracked_python
from scripts.ci_impact_symbols import symbol_delta
from scripts.ci_select_tests import (
    ImportGraph,
    import_graph,
    ready_test_selection,
    select_tests,
)
from scripts.ci_test_dependencies import test_inputs

LANES = ("ubuntu", "macos", "windows", "arm64")
PLATFORM_NAME = re.compile(
    r"windows|win32|darwin|macos|posix|aarch64|arm64|winreg|msvcrt|windll|_winapi"
    r"|fcntl|ntpath",
    re.IGNORECASE,
)
SKIPS = {"skip", "skipif", "xfail", "importorskip"}
PLATFORM_VALUES = {"win32", "darwin", "nt", "posix", "windows", "arm64", "aarch64"}


def _import_graph_at(root: Path, rev: str) -> ImportGraph:
    blobs = tracked_python(root, rev)

    def parse(file: Path) -> ast.Module:
        return parse_python(root, blobs[file.relative_to(root).as_posix()])

    return ImportGraph(
        root,
        files={module_name(path): root / path for path in blobs},
        parse=parse,
    )


def _static_drift_importers(
    root: Path, drift: ImpactDiff, tests: set[str]
) -> set[str] | None:
    """Prove a nonempty module-wide import closure for each unobserved change."""
    proved: set[int] = set()
    selected: set[str] = set()
    for rev, before in ((drift.base, True), (drift.head, False)):
        paths = [
            (index, module_name(path))
            for index, change in enumerate(drift.changes)
            if (path := change.before if before else change.after)
        ]
        if not paths:
            continue
        graph = _import_graph_at(root, rev)
        if any(not name.startswith("scripts.") for name in graph.unsafe):
            return None
        for test in tests:
            name = module_name(test)
            if name not in graph.files:
                continue
            directory = (root / test).parent
            closure = graph.reaches(name) | graph.fixture_dependencies(directory)
            if closure & graph.unsafe:
                return None
            relevant = [(index, module) for index, module in paths if module in closure]
            if relevant:
                selected.add(test)
                actual = graph.reaches(
                    name, imports_only=True
                ) | graph.fixture_dependencies(directory, imports_only=True)
                proved.update(index for index, module in relevant if module in actual)
    return selected if len(proved) == len(drift.changes) else None


def plan(
    root: Path,
    *,
    event: str,
    base: str,
    observations: Path,
    legacy: str,
    disabled: bool,
    ready_tier: bool = False,
    now: datetime | None = None,
) -> GateDecision:
    """The kill switch and evidence gaps use the untouched existing selection."""
    try:
        selection = parse_selection(json.loads(legacy) if legacy != "all" else legacy)
    except ValueError as error:
        raise ValueError(
            "--legacy must be 'all' or a JSON array of test paths"
        ) from error

    def fallback(mode: str) -> GateDecision:
        return {"mode": mode, "selection": selection}

    if disabled or event not in {"pull_request", "push"}:
        return fallback("legacy-disabled-or-outside-lane")
    diff = impact_diff(root, base, "HEAD")
    if event == "push" and base != diff.base:
        return fallback("legacy-non-linear-push")
    evidence, gap = observation_map(root, observations, diff.base)
    if gap:
        return fallback("legacy-observation-gap")
    manifest = evidence["manifest"]
    if not fresh_observations(root, manifest, now):
        return fallback("legacy-stale-map")
    tests = lane_tests(root, diff.head)
    candidates, reasons, unmatched = compute(
        root, diff, tests, evidence, symbol_only=True
    )
    if any(
        reason.startswith("universal-")
        for rules in reasons.values()
        for reason in rules
    ):
        if ready_tier and event == "pull_request" and isinstance(selection, list):
            paths = sorted(
                {
                    path
                    for change in diff.changes
                    for path in (change.before, change.after)
                    if path is not None
                }
            )
            return {
                "mode": "universal-fast",
                "selection": sorted(
                    set(selection)
                    | set(ready_test_selection(paths, "all", repository=root))
                ),
            }
        return {"mode": "universal-full", "selection": "all"}
    # Inputs the Linux map cannot model keep the static selector's answer
    # unless that fails open too (#2292).
    static = {path: select_tests([path], repository=root) for path in unmatched}
    selected = set(candidates["symbol"]).union(
        *(tests for tests in static.values() if tests != "all")
    )
    if "all" in static.values() or not selected:
        return fallback("legacy-unmatched-or-empty")
    drift = impact_diff(root, manifest["source_sha"], diff.base)
    extra = _drift_tests(
        root,
        diff,
        drift,
        tests,
        evidence,
        tests if selection == "all" else tests & set(selection),
    )
    if isinstance(extra, str):
        return fallback(extra)
    # A failed nightly's map leaves out its failing tests; keep the routed ones.
    unobserved = set(manifest.get("excluded_tests", ())) & tests
    if selection != "all":
        unobserved &= set(selection)
    return {
        "mode": "symbol",
        "selection": sorted(selected | (extra & tests) | unobserved),
    }


def _settings_changed(root: Path, path: str, before: str, after: str) -> bool:
    """A lock-identical manifest edit matters outside tasks, tool tables and versions."""

    def settings(rev: str) -> dict[str, Any] | None:
        try:
            data: dict[str, Any] = tomllib.loads(
                git_blob(root, rev, path).decode("utf-8")
            )
        except (subprocess.CalledProcessError, UnicodeError, tomllib.TOMLDecodeError):
            return None
        for table in ("project", "workspace"):
            if isinstance(data.get(table), dict):
                data[table].pop("version", None)
        if path == "pyproject.toml":
            data["tool"] = {"pytest": data.get("tool", {}).get("pytest")}
        else:
            data.pop("tasks", None)
            for feature in data.get("feature", {}).values():
                if isinstance(feature, dict):
                    feature.pop("tasks", None)
        return data

    old = settings(before)
    return old is None or old != settings(after)


def _drift_tests(
    root: Path,
    diff: ImpactDiff,
    drift: ImpactDiff,
    tests: set[str],
    evidence: dict[str, Any],
    legacy: set[str],
) -> set[str] | str:
    """Main's changes since the map count only where they can reach this PR."""
    changed = {path for c in diff.changes for path in (c.before, c.after) if path}
    modules = {module_name(path) for path in changed if path.endswith(".py")}
    graphs: dict[str, ImportGraph] = {}

    def graph(rev: str) -> ImportGraph:
        # The checked-out PR tree is the tested base plus the PR, so it decides
        # for every file the PR left alone; the static selector shares it.
        if rev == drift.head:
            return import_graph(root)
        if rev not in graphs:
            graphs[rev] = _import_graph_at(root, rev)
        return graphs[rev]

    def closure(path: str, rev: str) -> frozenset[str] | None:
        imports = graph(rev)
        name = module_name(path)
        if name not in imports.files:
            return None
        reached = imports.reaches(name)
        if path.startswith("tests/"):
            reached |= imports.fixture_dependencies((root / path).parent)
        return frozenset(reached)

    def reaches_pr(path: str, rev: str) -> bool:
        """New or edited tests are unobserved: any static path to the PR counts."""
        reached = closure(path, rev)
        return (
            path in changed
            or reached is None
            or bool(reached & modules)
            or any(
                not name.startswith("scripts.") for name in reached & graph(rev).unsafe
            )
        )

    def calls_into_pr(path: str, rev: str) -> bool:
        """Observed code gains new paths to the PR only through its own imports.

        Package initializers are followed so re-exported names still count.
        """
        imports = graph(rev)
        name = module_name(path)
        if path in changed or name not in imports.files or name in imports.unsafe:
            return True
        seen: set[str] = set()
        pending = [name]
        while pending:
            for target in imports.edges.get(pending.pop(), set()) - seen:
                seen.add(target)
                if target in modules:
                    return True
                if imports.files[target].name == "__init__.py":
                    pending.append(target)
        return False

    readers = test_inputs(root)
    extra: set[str] = set()
    unobserved: list[ChangedPath] = []
    for change in drift.changes:
        # The tested base's version decides; a deletion is judged as it was.
        path, rev = (
            (change.after, drift.head)
            if change.after is not None
            else (change.before, drift.base)
        )
        assert path is not None
        if path in tests:
            if reaches_pr(path, rev):
                extra.add(path)
        elif path.endswith(".py") and path.startswith(("tests/", SOURCE)):
            # Every import in the package runs its initializer.
            initializer = path.endswith("/__init__.py")
            if not (reaches_pr if initializer else calls_into_pr)(path, rev):
                continue
            if path == "tests/conftest.py":
                return "legacy-test-harness-changed-since-map"
            if path.startswith("tests/"):
                name = module_name(path)
                extra.update(
                    test
                    for test in tests
                    if (reached := closure(test, drift.head)) is None or name in reached
                )
            elif evidence["modules"].get(change.before or path):
                extra.update(_drifted_callers(root, drift, change, evidence))
            elif path not in changed:
                # The PR's own rules already treat its unobserved files.
                unobserved.append(change)
        elif path == "conftest.py":
            if calls_into_pr(path, rev):
                return "legacy-test-harness-changed-since-map"
        elif path in LOCKS:
            if path == "pixi.lock" or _settings_changed(
                root, path, drift.base, drift.head
            ):
                return "legacy-test-harness-changed-since-map"
            extra.update(_readers(readers, path) & legacy)
        elif path.startswith(("tests/", SOURCE)):
            known = _readers(readers, path)
            if not known:
                return (
                    "legacy-test-harness-changed-since-map"
                    if path.startswith("tests/")
                    else "legacy-unobserved-source-drift"
                )
            extra.update(known & legacy)
    if unobserved:
        if any(
            path.endswith(("/__init__.py", "/__main__.py"))
            for change in unobserved
            for path in (change.before, change.after)
            if path
        ):
            return "legacy-unobserved-source-drift"
        unknown = ImpactDiff(drift.base, drift.head, tuple(unobserved))
        importers = _static_drift_importers(root, unknown, tests)
        if importers is None:
            return "legacy-unobserved-source-drift"
        static, _, _ = compute(root, unknown, tests, evidence, symbol_only=True)
        extra.update(importers | set(static["symbol"]))
    return extra


def _drifted_callers(
    root: Path, drift: ImpactDiff, change: ChangedPath, evidence: dict[str, Any]
) -> set[str]:
    """Tests that ran a drifted function at map time, or the whole module.

    A new call path into the PR runs through a changed function, so its
    observed callers stand in for every test that may now reach the PR.
    """
    old = change.before or change.after
    assert old is not None
    users = set(evidence["modules"].get(old, ()))
    if change.before is None or change.after is None:
        return users
    try:
        before = git_blob(root, drift.base, change.before)
        after = git_blob(root, drift.head, change.after)
        scopes = changed_scopes(module_scopes(before), module_scopes(after))
        broad = symbol_delta(before, after).broad
    except (SyntaxError, ValueError, subprocess.CalledProcessError):
        return users
    if scopes.initialization or broad:
        return users
    functions: dict[str, list[str]] = evidence["functions"].get(old, {})
    return {test for name in scopes.functions for test in functions.get(name, ())}


def _readers(readers: dict[str, frozenset[str]], path: str) -> set[str]:
    return {
        test
        for pattern, owners in readers.items()
        if fnmatch.fnmatchcase(path, pattern)
        for test in owners
    }


def _names_platform(tree: ast.AST) -> bool:
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        )
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        match node:
            case ast.Attribute(attr=name) if (
                ast.unparse(node) in {"sys.platform", "os.name"}
                or ast.unparse(node).startswith("platform.")
                or PLATFORM_NAME.search(name)
            ):
                return True
            case ast.Name(id=name) | ast.alias(name=name) if (
                name == "platform" or PLATFORM_NAME.search(name)
            ):
                return True
            case ast.ImportFrom(module=str(module)) if PLATFORM_NAME.search(module):
                return True
            case ast.Constant(value=str(value)) if (
                id(node) not in docstrings and value.lower() in PLATFORM_VALUES
            ):
                return True
    return False


def platform_sensitive(source: bytes) -> bool:
    """Code that names a platform can take branches a Linux map never saw."""
    try:
        return _names_platform(ast.parse(source))
    except (SyntaxError, ValueError):
        return True


def platform_skips(source: bytes) -> bool:
    """A test that skips or returns early on a platform check is partly unobserved.

    Tests that only patch or compare platform values still run, and are
    observed, on Linux.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return True

    def skips(node: ast.AST) -> bool:
        match node:
            case ast.Call(func=ast.Attribute(attr=name) | ast.Name(id=name)):
                return name in SKIPS
            case ast.Return():
                return True
        return False

    for node in ast.walk(tree):
        match node:
            case ast.Call() if skips(node) and any(
                _names_platform(argument)
                for argument in (*node.args, *(item.value for item in node.keywords))
            ):
                return True
            case ast.If(test=test, body=body, orelse=orelse) if _names_platform(
                test
            ) and any(
                skips(child) for part in (*body, *orelse) for child in ast.walk(part)
            ):
                return True
    return False


def _platform_sensitive_change(root: Path, diff: ImpactDiff) -> bool:
    for change in diff.changes:
        for path, rev in ((change.before, diff.base), (change.after, diff.head)):
            if path is None or not path.startswith(SOURCE) or not path.endswith(".py"):
                continue
            if PLATFORM_NAME.search(path) or platform_sensitive(
                git_blob(root, rev, path)
            ):
                return True
    return False


def lane_plans(
    root: Path,
    *,
    base: str,
    observations: Path,
    legacy: str,
    disabled: bool = False,
    now: datetime | None = None,
) -> dict[str, GateDecision]:
    """Derive every lane from one Linux decision, keeping what Linux cannot vouch for.

    macOS, Windows and ARM64 keep their routed tests when the PR changes
    platform-specific source, plus routed tests that skip on a platform check
    or that the Linux map never observed.
    """
    linux = plan(
        root,
        event="pull_request",
        base=base,
        observations=observations,
        legacy=legacy,
        disabled=disabled,
        ready_tier=True,
        now=now,
    )
    routed = parse_selection(json.loads(legacy) if legacy != "all" else legacy)
    diff = impact_diff(root, base, "HEAD")
    if linux["mode"] != "symbol":
        # Other platforms never run more than their routed selection.
        other: GateDecision = {"mode": linux["mode"], "selection": routed}
    elif _platform_sensitive_change(root, diff):
        other = {
            "mode": "legacy-platform-sensitive-change",
            "selection": routed,
        }
    else:
        evidence, _ = observation_map(root, observations, diff.base)
        observed = set(evidence["observed_tests"])
        candidates = lane_tests(root, diff.head) if routed == "all" else set(routed)
        kept = {
            test
            for test in candidates
            if test not in observed
            or not (file := root / test).is_file()
            or platform_skips(file.read_bytes())
        }
        other = {
            "mode": "symbol-platform",
            "selection": sorted(set(linux["selection"]) | kept),
        }
    return {lane: linux if lane == "ubuntu" else other for lane in LANES}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--legacy", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--disabled", action="store_true")
    parser.add_argument("--ready-tier", action="store_true")
    parser.add_argument("--verify-wiring", action="store_true")
    parser.add_argument(
        "--platform-lanes",
        type=Path,
        metavar="GITHUB_OUTPUT",
        help="Append macos_tests, windows_tests and arm64_tests for a ready PR.",
    )
    args = parser.parse_args()
    if args.platform_lanes is not None:
        try:
            lanes = lane_plans(
                Path.cwd().resolve(),
                base=args.base,
                observations=args.observations,
                legacy=args.legacy,
                disabled=args.disabled or args.event != "pull_request",
            )
        except ValueError as error:
            parser.error(str(error))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(lanes) + "\n", encoding="utf-8")
        with args.platform_lanes.open("a", encoding="utf-8") as output:
            for lane in LANES[1:]:
                selection = lanes[lane]["selection"]
                output.write(
                    f"{lane}_tests="
                    + (selection if selection == "all" else json.dumps(selection))
                    + "\n"
                )
            output.write(f"platform_mode={lanes['macos']['mode']}\n")
        print(f"macOS, Windows and ARM64 selection: {lanes['macos']['mode']}.")
        return
    try:
        decision = plan(
            Path.cwd().resolve(),
            event=args.event,
            base=args.base,
            observations=args.observations,
            legacy=args.legacy,
            disabled=args.disabled,
            ready_tier=args.ready_tier,
        )
    except ValueError as error:
        parser.error(str(error))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(decision) + "\n", encoding="utf-8")
    if args.verify_wiring:
        mode = decision["mode"]
        if mode in {"symbol", "universal-full", "universal-fast"}:
            print(f"Verified fresh Linux selector map: {mode}.")
        else:
            print(
                f"::warning::Linux symbol gate did not activate: {mode}; using current selection."
            )
            raise SystemExit(3)


if __name__ == "__main__":
    main()
