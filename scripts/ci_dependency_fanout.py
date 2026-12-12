"""Report one-source-file test selection and static import hubs (no tests run)."""

from __future__ import annotations

import argparse
import math
from collections import Counter
from pathlib import Path
from statistics import median

from scripts.ci_select_tests import (
    APP_PACKAGE,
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


def report(root: Path, *, top: int) -> str:
    root = root.resolve()
    graph = import_graph(root)
    total_tests = len(selection_context(root).tests)
    source = {
        module: file.relative_to(root).as_posix()
        for module, file in graph.files.items()
        if module == APP_PACKAGE or module.startswith(APP_PACKAGE + ".")
    }
    if not source:
        raise ValueError(f"No source modules found under {root / 'src'}")
    rows = []
    for module, path in sorted(source.items()):
        selected = select_tests([path], repository=root)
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
    lines = [
        f"Source modules: {len(source)}; test files: {total_tests}",
        f"Test fan-out: median {median(counts):g}; p90 {counts[math.ceil(0.9 * len(counts)) - 1]}",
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
    args = parser.parse_args()
    if args.top < 0:
        parser.error("--top must be non-negative")
    try:
        print(report(args.repository, top=args.top))
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
