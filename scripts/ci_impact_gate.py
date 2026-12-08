"""Plan only the authoritative regular Linux pytest selection."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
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
    selection_context,
)
from scripts.ci_test_dependencies import test_inputs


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
    return {"mode": "symbol", "selection": sorted(selected | (extra & tests))}


def _prune_unrelated_tasks(data: dict[str, Any]) -> None:
    features = [data, *data.get("feature", {}).values()]
    scopes = [
        *features,
        *(target for f in features for target in f.get("target", {}).values()),
    ]
    tasks = [scope["tasks"] for scope in scopes if "tasks" in scope]
    needed: set[str] = set()
    pending = ["test-ci"]
    while pending:
        name = pending.pop()
        if name in needed:
            continue
        needed.add(name)
        for table in tasks:
            task = table.get(name)
            if isinstance(task, dict):
                dependencies = task.get("depends-on", [])
                if isinstance(dependencies, str):
                    dependencies = [dependencies]
                if not isinstance(dependencies, list):
                    return
                for dependency in dependencies:
                    dep = (
                        dependency.get("task")
                        if isinstance(dependency, dict)
                        else dependency
                    )
                    if not isinstance(dep, str):
                        return  # An unknown task dependency makes all tasks relevant.
                    pending.append(dep)
    for scope in scopes:
        if "tasks" in scope:
            relevant = {
                name: task
                for name, task in scope.pop("tasks").items()
                if name in needed
            }
            if relevant:
                scope["tasks"] = relevant


def _settings_changed(root: Path, path: str, before: str, after: str) -> bool:
    """Keep pytest settings and the executed Pixi task graph in lock-identical drift."""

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
            try:
                _prune_unrelated_tasks(data)
            except (AttributeError, TypeError):
                return None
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
    """Keep routed tests affected by drift, even without a direct import path."""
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
        """An import path or uncertainty can bring in tests outside legacy routing."""
        reached = closure(path, rev)
        return (
            path in changed
            or reached is None
            or bool(reached & modules)
            or any(
                not name.startswith("scripts.") for name in reached & graph(rev).unsafe
            )
        )

    readers = test_inputs(root)
    extra: set[str] = set()
    unobserved: dict[bool, list[ChangedPath]] = {True: [], False: []}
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
        elif path in {"conftest.py", "tests/conftest.py"}:
            return "legacy-test-harness-changed-since-map"
        elif path.endswith(".py") and path.startswith(("tests/", SOURCE)):
            reaches = reaches_pr(path, rev)
            # Callbacks and fixtures can affect a routed test without importing PR code.
            eligible = tests if reaches else legacy
            if path.startswith("tests/"):
                if path.endswith("/conftest.py"):
                    directory = path.removesuffix("conftest.py")
                    extra.update(
                        test for test in eligible if test.startswith(directory)
                    )
                else:
                    name = module_name(path)
                    extra.update(
                        test
                        for test in eligible
                        if (reached := closure(test, rev)) is None or name in reached
                    )
            elif evidence["modules"].get(change.before or path):
                extra.update(_drifted_callers(root, drift, change, evidence) & eligible)
            elif path not in changed:
                # The PR's own rules already treat its unobserved files.
                unobserved[reaches].append(change)
        elif path in LOCKS:
            if path == "pixi.lock" or _settings_changed(
                root, path, drift.base, drift.head
            ):
                return "legacy-test-harness-changed-since-map"
            extra.update(_readers(root, readers, path) & legacy)
        elif path.startswith(("tests/", SOURCE)):
            known = _readers(root, readers, path)
            if not known:
                return (
                    "legacy-test-harness-changed-since-map"
                    if path.startswith("tests/")
                    else "legacy-unobserved-source-drift"
                )
            extra.update(known & legacy)
    for reaches, changes in unobserved.items():
        if not changes:
            continue
        if any(
            path.endswith(("/__init__.py", "/__main__.py"))
            for change in changes
            for path in (change.before, change.after)
            if path
        ):
            return "legacy-unobserved-source-drift"
        unknown = ImpactDiff(drift.base, drift.head, tuple(changes))
        importers = _static_drift_importers(root, unknown, tests)
        if importers is None:
            return "legacy-unobserved-source-drift"
        if reaches:
            static, _, _ = compute(root, unknown, tests, evidence, symbol_only=True)
            extra.update(importers | set(static["symbol"]))
        else:
            extra.update(importers & legacy)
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
    functions: dict[str, list[str]] = evidence["functions"].get(old, {})
    if (
        scopes.initialization
        or broad
        or any(not functions.get(name) for name in scopes.functions)
    ):
        return users
    return {test for name in scopes.functions for test in functions[name]}


def _readers(root: Path, readers: dict[str, frozenset[str]], path: str) -> set[str]:
    owners = {
        owner
        for pattern, modules in readers.items()
        if fnmatch.fnmatchcase(path, pattern)
        for owner in modules
    }
    if not owners:
        return set()
    context = selection_context(root)
    modules = {context.by_path[owner] for owner in owners if owner in context.by_path}
    return (owners & context.tests.keys()) | {
        test for test, reached in context.closures.items() if reached & modules
    }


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
    args = parser.parse_args()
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
