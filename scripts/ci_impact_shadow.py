"""Analyze Linux symbol selection and support offline advisory comparisons."""

from __future__ import annotations

import argparse
import fnmatch
import gzip
import hashlib
import html
import json
import platform
import subprocess
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, TypedDict

from scripts.ci_impact_diff import ImpactDiff, git_blob, impact_diff
from scripts.ci_impact_import_smoke import smoke_package
from scripts.ci_impact_observations import SCHEMA
from scripts.ci_impact_observations import SOURCE as SOURCE
from scripts.ci_impact_results import file_results
from scripts.ci_impact_scopes import (
    ChangedScopes,
    changed_scopes,
    decisive_module_scope,
    module_contract_tests,
    module_scopes,
    shadow_candidates,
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
from scripts.ci_impact_wide import command_groups, sample_callers
from scripts.ci_run_tests import test_targets
from scripts.ci_select_tests import CI_TESTS, ci_path
from scripts.ci_test_dependencies import (
    docs_test_targets,
    is_test_filename,
    test_inputs,
)

VARIANTS = ("decisive", "tight", "symbol", "widely_called")
LOCKS = {"pixi.toml", "pixi.lock", "pyproject.toml"}


class GateDecision(TypedDict):
    mode: str
    selection: Literal["all"] | list[str]


def parse_selection(value: object) -> Literal["all"] | list[str]:
    if value == "all":
        return "all"
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError("selection must be 'all' or a JSON array of test paths")


def fresh_observations(
    root: Path, manifest: dict[str, Any], now: datetime | None = None
) -> bool:
    recorded = manifest.get("recorded_at")
    try:
        if recorded is None:
            recorded = subprocess.check_output(
                ["git", "show", "-s", "--format=%cI", manifest["source_sha"]],
                cwd=root,
                text=True,
                encoding="utf-8",
            ).strip()
        age = (now or datetime.now(timezone.utc)) - datetime.fromisoformat(recorded)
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
            # Schema 2 maps came only from passing runs: nothing was excluded.
            meta["schema"] not in {2, SCHEMA}
            or meta["platform"] != "Linux"
            or meta["machine"] != "x86_64"
            or meta["profile"] != "ubuntu-x64/all/skip-independent=false"
            or meta["python"] != platform.python_version()
            or meta["run_id"] < 1
            or meta["attempt"] < 1
            or not data["observed_tests"]
            or not all(
                isinstance(
                    paths := meta.get(key, [] if meta["schema"] == 2 else None), list
                )
                and all(isinstance(path, str) for path in paths)
                for key in ("excluded_tests", "excluded_sources")
            )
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
        ) or any(
            set(meta.get(excluded, ())).intersection(data[key])
            for excluded, keys in (
                ("excluded_tests", ("observed_tests", "seconds")),
                ("excluded_sources", ("modules", "functions", "symbol_reads")),
            )
            for key in keys
        ):
            raise ValueError
        return data, None
    except (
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
    *,
    symbol_only: bool = False,
    line_override: tuple[str, str, set[str]] | None = None,
) -> tuple[dict[str, list[str]], dict[str, set[str]], list[str]]:
    reasons: dict[str, set[str]] = defaultdict(set)
    variants = ("symbol",) if symbol_only else VARIANTS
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
        return {name: sorted(tests) for name in variants}, reasons, [path]
    shared = {
        t.split("::", 1)[0] for t in docs_test_targets(sorted(paths), repository=root)
    }
    observed_calls: set[str] = set()
    line_calls: set[str] = set()
    wide_calls: set[str] = set()
    scopes = {}
    module_users = {}
    symbol_users = {}
    unmodeled = []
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
        if ci_path(path):
            shared.update(CI_TESTS)
            reasons[path].add("ci-policy")
        readers = {
            test
            for pattern, owners in resources.items()
            if fnmatch.fnmatchcase(path, pattern)
            for test in owners
        }
        if readers:
            shared.update(readers)
            reasons[path].add("declared-or-static-input-readers")
    if any("universal-interpreter-or-root-pytest" in r for r in reasons.values()):
        return {name: sorted(tests) for name in variants}, reasons, []
    old_users = new_users = None
    modules: dict[str, list[str]] = evidence.get("modules", {})
    functions: dict[str, dict[str, list[str]]] = evidence.get("functions", {})
    readers_by_symbol: dict[str, dict[str, list[str]]] = evidence.get(
        "symbol_reads", {}
    )
    observed = set(evidence.get("observed_tests", ()))
    groups = {} if symbol_only else command_groups(modules)
    for change in diff.changes:
        source = change.after or change.before
        assert source is not None
        if not source.endswith(".py") or not source.startswith((SOURCE, "tests/")):
            if not reasons[source] and not source.endswith(".md"):
                unmodeled.append(source)
            continue
        if source in tests:
            continue
        if old_users is None:
            old_users = StaticUsers(root, diff.base)
            new_users = StaticUsers(root, diff.head)
        assert new_users is not None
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
                return {name: sorted(tests) for name in variants}, reasons, []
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
                {name: sorted(tests) for name in variants},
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
            if line_override is not None:
                line_calls.update(
                    line_override[2] if line_override[:2] == (source, fn) else callers
                )
            if not symbol_only:
                sampled = sample_callers(
                    source,
                    fn,
                    callers,
                    observed,
                    groups,
                    contracts,
                    change=change_scope,
                    existed=fn in before_scopes.functions
                    and fn in after_scopes.functions,
                )
                wide_calls.update(sampled.selected)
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
    if symbol_only:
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
    else:
        # Overlapping non-sampled reasons must never be subtracted from wide.
        candidates = shadow_candidates(
            shared | observed_calls,
            module_users,
            scopes,
            tests,
            SYMBOL_CONTRACTS,
            symbol_module_users=symbol_users,
            widely_called_shared=shared | wide_calls,
        )
    if not symbol_only and line_override is not None:
        candidates["line"] = symbol_candidates(
            shared | line_calls,
            module_users,
            scopes,
            tests,
            SYMBOL_CONTRACTS,
            symbol_users,
        )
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


def main() -> None:
    from scripts.ci_impact_lines import line_callers

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--line-map", type=Path)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--selection", required=True)
    parser.add_argument("--outcome", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--gate-decision", type=Path)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    diff = impact_diff(root, "HEAD^1", "HEAD")
    source_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD^2"], text=True, encoding="utf-8"
    ).strip()
    tests = lane_tests(root, diff.head)
    evidence, gap = observation_map(root, args.observations, diff.base)
    override, line_status = (
        line_callers(root, diff, args.line_map, evidence, tests)
        if args.line_map is not None
        else (None, "no-paired-map")
    )
    candidates, reasons, unmatched = compute(
        root, diff, tests, evidence, line_override=override
    )
    import_probe = (
        smoke_package(root)
        if any("eager-import-smoke" in rule for rule in reasons.values())
        else "not selected"
    )
    actual_selection = test_targets(args.selection)
    requested = tests if actual_selection is None else tests & set(actual_selection)
    gate_decision: GateDecision = {"mode": "legacy", "selection": sorted(requested)}
    if args.gate_decision is not None and args.gate_decision.is_file():
        try:
            decision = json.loads(args.gate_decision.read_text(encoding="utf-8"))
            if not isinstance(decision, dict) or not isinstance(
                decision.get("mode"), str
            ):
                raise ValueError("missing gate decision mode")
            gate_decision = {
                "mode": decision["mode"],
                "selection": parse_selection(decision.get("selection")),
            }
        except (OSError, ValueError):
            gate_decision["mode"] = "unknown-invalid-decision"
    enforced = gate_decision["selection"]
    effective = tests if enforced == "all" else tests & set(enforced)
    invalid_decision = gate_decision["mode"] == "unknown-invalid-decision"
    if override is not None and (
        gate_decision["mode"] != "symbol"
        or unmatched
        or effective != set(candidates["symbol"])
        or not candidates.get("line")
    ):
        line_status = "symbol-fallback-or-unmodeled"
    if line_status != "eligible":
        candidates["line"] = sorted(effective)
    actual: dict[str, Any] = {}
    unmapped = 0
    receipt = "No regular pytest receipt (not run, cache-only, or interrupted)."
    if args.junit.is_file():
        try:
            actual, unmapped = file_results(args.junit, tests)
            receipt = "Local pytest JUnit receipt."
        except (ET.ParseError, OSError, ValueError):
            receipt = "Pytest JUnit receipt is incomplete or invalid."
    failures = {t for t, r in actual.items() if r["failed"]}
    passed = {t for t, r in actual.items() if r["passed"] and not r["failed"]}
    completed = failures | passed
    seconds: dict[str, float] = evidence.get("seconds", {})
    baseline_timed = requested & seconds.keys()
    baseline_minutes = (
        round(sum(seconds[t] for t in baseline_timed) / 60, 3)
        if baseline_timed
        else None
    )
    report: dict[str, Any] = {
        "schema": 1,
        "run_id": args.run_id,
        "attempt": args.attempt,
        "tested_tree": diff.head,
        "tested_base": diff.base,
        "pr_head": source_head,
        "observations": evidence.get("manifest"),
        "observation_gap": gap,
        "unmatched_inputs": unmatched,
        "actual_selected": sorted(requested),
        "effective_selected": sorted(effective),
        "gate_mode": gate_decision["mode"],
        "tested_git_tree": subprocess.check_output(
            ["git", "rev-parse", "HEAD^{tree}"], text=True, encoding="utf-8"
        ).strip(),
        "actual_estimated_test_minutes": baseline_minutes,
        "actual_timed_files": len(baseline_timed),
        "actual_results": actual,
        "unmapped_cases": unmapped,
        "run_outcome": args.outcome,
        "receipt": receipt,
        "advisory_package_import_smoke": import_probe,
        "rule_reasons": {p: sorted(r) for p, r in reasons.items()},
        "variants": {},
    }
    summary = [
        "### Linux x64 test selection shadow (advisory)",
        f"Actual selector: {len(requested)} files before cache; {len(completed)} files with pass/fail observations.",
        (
            "Enforced selector unknown: invalid gate receipt; showing legacy selection."
            if invalid_decision
            else f"Enforced selector: {gate_decision['mode']} ({len(effective)} files before cache)."
        ),
        receipt,
        gap or f"Observation map: `{evidence['manifest']['source_sha']}`.",
        f"Advisory symbol/helper package-import smoke: {import_probe}.",
        "",
        "| Candidate | Files | Est. test-min | Timing files | Observed omitted failures | Unobserved selected |",
        "|---|---:|---:|---:|---:|---:|",
        f"| current | {len(requested)} | {baseline_minutes if baseline_minutes is not None else 'n/a'} | "
        f"{len(baseline_timed)} | {len(failures - requested)} | {len(requested - completed)} |",
    ]

    def estimated_with_imputation(selected: set[str]) -> float | None:
        if not seconds:
            return None
        default = max(seconds.values())
        return round(
            sum(seconds.get(test, default) for test in sorted(selected)) / 60, 3
        )

    for name, targets in candidates.items():
        selected = set(targets)
        timed = selected & seconds.keys()
        minutes = round(sum(seconds[t] for t in timed) / 60, 3) if timed else None
        omitted_failures = sorted(failures - selected)
        report["variants"][name] = {
            "selected": targets,
            "omitted": sorted(tests - selected),
            "estimated_test_minutes": minutes,
            "timed_files": len(timed),
            "observed_omitted_failures": omitted_failures,
            "observed_omitted_passes": sorted(passed - selected),
            "selected_without_pass_or_fail": sorted(selected - completed),
        }
        if name == "line":
            minutes = estimated_with_imputation(selected)
            symbol_minutes = estimated_with_imputation(effective)
            report["variants"][name].update(
                status=line_status,
                estimated_test_minutes=minutes,
                estimated_minutes_saved_vs_enforced=(
                    round(symbol_minutes - minutes, 3)
                    if symbol_minutes is not None and minutes is not None
                    else None
                ),
                nightly_recall=None,
            )
        summary.append(
            f"| {name} | {len(selected)} | {minutes if minutes is not None else 'n/a'} | "
            f"{len(timed)} | {len(omitted_failures)} | {len(selected - completed)} |"
        )
    for name, targets in candidates.items():
        summary.extend(
            (
                "",
                f"<details><summary>{name}: selected files</summary>",
                "",
                *(f"<code>{html.escape(test)}</code><br>" for test in targets),
                "",
                "</details>",
            )
        )
    report["comparable"] = bool(
        gap is None
        and not unmatched
        and completed
        and args.outcome in {"success", "failure"}
        and unmapped == 0
        and gate_decision["mode"] != "symbol"
        and not invalid_decision
    )
    summary.extend(
        (
            "",
            f"Line shadow: {line_status}. Unknown line-arm timings use the maximum "
            "observed file duration. Nightly recall is unavailable until reproducible "
            "failures can be tied to this exact tree by the backstop.",
            f"Unmatched inputs: {len(unmatched)}. Unmapped JUnit cases: {unmapped}.",
            "An omitted failure is a triage lead, not proof of PR origin. "
            "Untested, skipped, cached and certified work is not a pass observation.",
            "Times are summed pytest case durations, not runner wall time; unknown timings are excluded.",
            "See the `test-selection-shadow` artifact for selected files and details.",
        )
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with args.summary.open("a", encoding="utf-8") as stream:
        stream.write("\n".join(summary) + "\n")


if __name__ == "__main__":
    main()
