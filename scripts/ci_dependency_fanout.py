"""Report one-source-file test selection and static import hubs (no tests run)."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

from scripts.ci_select_tests import (
    APP_PACKAGE,
    explain_selection,
    import_graph,
    select_tests,
    selection_context,
)
from scripts.ci_test_dependencies import ROOT

_HUB_ROOTS = (
    "main",
    "server.worker",
    "server.job_invocation",
    "server.library_fingerprint",
)


def _module_seconds(root: Path) -> dict[str, float]:
    baseline = root / "scripts" / "ci_test_budget_baseline.json"
    if not baseline.is_file():
        return {}
    try:
        data = json.loads(baseline.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    modules = data.get("modules")
    if not isinstance(modules, dict):
        return {}
    return {
        name: float(entry[0])
        for name, entry in modules.items()
        if isinstance(entry, list) and entry and isinstance(entry[0], (int, float))
    }


def report(root: Path, *, top: int) -> str:
    root = root.resolve()
    graph = import_graph(root)
    all_tests = set(selection_context(root).tests)
    total_tests = len(all_tests)
    source = {
        module: file.relative_to(root).as_posix()
        for module, file in graph.files.items()
        if module == APP_PACKAGE or module.startswith(APP_PACKAGE + ".")
    }
    if not source:
        raise ValueError(f"No source modules found under {root / 'src'}")
    rows = []
    floor: set[str] | None = None
    leaf_command_floor: set[str] | None = None
    for module, path in sorted(source.items()):
        selected = select_tests([path], repository=root)
        selected_set = all_tests if isinstance(selected, str) else set(selected)
        floor = selected_set if floor is None else (floor & selected_set)
        if module.startswith(f"{APP_PACKAGE}.commands.") and not path.endswith(
            "/__init__.py"
        ):
            leaf_command_floor = (
                selected_set
                if leaf_command_floor is None
                else (leaf_command_floor & selected_set)
            )
        rows.append(
            (module, "all" if isinstance(selected, str) else str(len(selected)))
        )
    counts = sorted(total_tests if count == "all" else int(count) for _, count in rows)
    sizes = {
        module: len(graph.reaches(module, imports_only=True) & source.keys())
        for module in source
    }
    importers = Counter(
        target
        for importer in source
        for target in graph.import_edges.get(importer, ())
        if target != importer and target in source
    )
    timings = _module_seconds(root)
    active_floor = (
        leaf_command_floor if leaf_command_floor is not None else (floor or set())
    )
    floor_seconds = sum(timings.get(test, 0.0) for test in active_floor)
    floor_label = (
        f"{len(active_floor)} files ({floor_seconds:.1f}s)"
        if timings
        else f"{len(active_floor)} files"
    )
    lines = [
        f"Source modules: {len(source)}; test files: {total_tests}",
        f"Test fan-out: median {median(counts):g}; p90 {counts[math.ceil(0.9 * len(counts)) - 1]}",
        f"Selection floor: {floor_label}",
        "Top import hubs (direct source importers, reachable source modules):",
    ]
    for target in sorted(
        importers, key=lambda name: (-importers[name], -sizes[name], name)
    )[:top]:
        lines.append(f"  {importers[target]:4} -> {target} ({sizes[target]})")
    lines.append("Key hub import edges (ranked by target closure; counts can overlap):")
    for name in _HUB_ROOTS:
        module = f"{APP_PACKAGE}.{name}"
        if module not in source:
            continue
        lines.append(f"  {module} ({sizes[module]}):")
        edges = (
            target
            for target in graph.import_edges.get(module, ())
            if target in source and target != module
        )
        for target in sorted(edges, key=lambda name: (-sizes[name], name))[:top]:
            lines.append(f"    -> {target} ({sizes[target]})")
    lines.extend(("", "module\ttests_selected\timports_reachable"))
    lines.extend(f"{module}\t{count}\t{sizes[module]}" for module, count in rows)
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=ROOT)
    parser.add_argument(
        "--top", type=int, default=5, help="Number of hubs and edges per root"
    )
    parser.add_argument(
        "--explain",
        nargs=2,
        metavar=("CHANGED", "TEST"),
        help="Explain why TEST is selected for CHANGED (prints the shortest edge path).",
    )
    args = parser.parse_args()
    if args.explain is not None:
        print(
            explain_selection(
                args.explain[0], args.explain[1], repository=args.repository
            )
        )
        return
    if args.top < 0:
        parser.error("--top must be non-negative")
    try:
        print(report(args.repository, top=args.top))
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
