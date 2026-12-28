"""Ratchet user-facing text against docs/terminology.md and docs/ai-isms.md.

Rules are read directly from the fenced JSON blocks in those two documents so
the docs remain the single source of truth. Reviewed exceptions live in
scripts/check_terminology_allowlist.json (each with a reason), and remaining
uncleaned violations are ratcheted in scripts/check_terminology_baseline.json
so the count can only shrink.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tokenize
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
RULE_SOURCES: tuple[tuple[Path, str], ...] = (
    (Path("docs/terminology.md"), "terminology-rules"),
    (Path("docs/ai-isms.md"), "ai-isms-rules"),
)
ALLOWLIST = Path("scripts/check_terminology_allowlist.json")
BASELINE = Path("scripts/check_terminology_baseline.json")

# Internal/developer/meta Markdown documents that are not end-user docs or that
# quote banned phrases as rules or historical changelogs.
EXCLUDED_DOC_PATHS: frozenset[str] = frozenset(
    {
        "docs/ai-isms.md",
        "docs/bootstrap_compression_results.md",
        "docs/ci_failures.md",
        "docs/ci_routing.md",
        "docs/compiler_caches.md",
        "docs/developer_setup.md",
        "docs/install_testing.md",
        "docs/next_parity_fixture.md",
        "docs/process_rules.md",
        "docs/releasing.md",
        "docs/site_generation.md",
        "docs/terminology.md",
        "gui/docs/CHANGELOG.md",
    }
)

VALID_SCOPES: frozenset[str] = frozenset({"gui-strings", "cli-help", "docs", "site"})

_FENCE_OPEN_RE = re.compile(r"^\s*```json\s+([a-z0-9_-]+)\s*$")
_FENCE_LINE_RE = re.compile(r"^\s*(?:```|~~~)")
_INLINE_CODE_RE = re.compile(r"(``[^`\n]+``|`[^`\n]+`)")
_TOML_KEY_RE = re.compile(r'^\s*"((?:[^"\\]|\\.)+)"\s*=')


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: re.Pattern[str]
    scopes: frozenset[str]
    replacement: str
    context_pattern: re.Pattern[str] | None = None
    exclude_patterns: tuple[re.Pattern[str], ...] = ()
    english_only: bool = False
    source: str = ""
    note: str = ""


@dataclass(frozen=True)
class Finding:
    path: str
    scope: str
    line: int
    rule: str
    match: str
    snippet: str
    replacement: str
    location: str = ""


@dataclass(frozen=True)
class AllowlistEntry:
    path: str
    rule: str
    match: str
    reason: str
    location: str = ""
    contains: str = ""
    count: int = 1


def _extract_fenced_json(markdown: str, tag: str, source_label: str) -> Any:
    lines = markdown.splitlines()
    collecting = False
    buffer: list[str] = []
    for line in lines:
        if not collecting:
            match = _FENCE_OPEN_RE.match(line)
            if match and match[1] == tag:
                collecting = True
        else:
            if line.strip().startswith("```"):
                return json.loads("\n".join(buffer))
            buffer.append(line)
    raise ValueError(f"{source_label}: missing fenced ```json {tag} rule block")


def load_rules(root: Path = ROOT) -> tuple[Rule, ...]:
    rules: list[Rule] = []
    seen_ids: set[str] = set()
    for relative, tag in RULE_SOURCES:
        source_path = root / relative
        raw = _extract_fenced_json(
            source_path.read_text(encoding="utf-8"), tag, relative.as_posix()
        )
        if not isinstance(raw, list) or not raw:
            raise ValueError(
                f"{relative.as_posix()}: rule block must be a non-empty list"
            )
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError(f"{relative.as_posix()}: each rule must be an object")
            rule_id = item.get("id")
            pattern_text = item.get("pattern")
            replacement = item.get("replacement")
            scopes_raw = item.get("scopes")
            if (
                not isinstance(rule_id, str)
                or not rule_id
                or not isinstance(pattern_text, str)
                or not pattern_text
                or not isinstance(replacement, str)
                or not replacement
                or not isinstance(scopes_raw, list)
                or not scopes_raw
                or not all(isinstance(s, str) and s in VALID_SCOPES for s in scopes_raw)
            ):
                raise ValueError(
                    f"{relative.as_posix()}: invalid rule definition: {item!r}"
                )
            if rule_id in seen_ids:
                raise ValueError(f"Duplicate rule id: {rule_id}")
            seen_ids.add(rule_id)
            flags = re.IGNORECASE if item.get("ignore_case", False) else 0
            context_raw = item.get("context_pattern")
            context_re = (
                re.compile(context_raw, re.IGNORECASE)
                if isinstance(context_raw, str) and context_raw
                else None
            )
            excludes_raw = item.get("exclude_patterns") or []
            if not isinstance(excludes_raw, list) or not all(
                isinstance(pat, str) for pat in excludes_raw
            ):
                raise ValueError(
                    f"{relative.as_posix()}: exclude_patterns must be a list of strings"
                )
            excludes = tuple(re.compile(pat, re.IGNORECASE) for pat in excludes_raw)
            note = item.get("note", "")
            rules.append(
                Rule(
                    id=rule_id,
                    pattern=re.compile(pattern_text, flags),
                    scopes=frozenset(scopes_raw),
                    replacement=replacement,
                    context_pattern=context_re,
                    exclude_patterns=excludes,
                    english_only=bool(item.get("english_only", False)),
                    source=relative.as_posix(),
                    note=note if isinstance(note, str) else "",
                )
            )
    return tuple(rules)


def load_allowlist(path: Path) -> tuple[AllowlistEntry, ...]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries_raw = raw.get("exceptions") if isinstance(raw, dict) else None
    if not isinstance(entries_raw, list):
        raise ValueError(f"{path}: expected top-level 'exceptions' list")
    entries: list[AllowlistEntry] = []
    for index, item in enumerate(entries_raw):
        if not isinstance(item, dict):
            raise ValueError(f"{path}: exception #{index} must be an object")
        entry_path = item.get("path")
        rule = item.get("rule")
        match = item.get("match")
        reason = item.get("reason")
        location = item.get("location", "")
        contains = item.get("contains", "")
        count = item.get("count", 1)
        if (
            not isinstance(entry_path, str)
            or not entry_path.strip()
            or not isinstance(rule, str)
            or not rule.strip()
            or not isinstance(match, str)
            or not match.strip()
            or not isinstance(reason, str)
            or not reason.strip()
            or not isinstance(location, str)
            or not isinstance(contains, str)
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count < 1
        ):
            raise ValueError(
                f"{path}: exception #{index} needs non-empty path, rule, match, reason and positive count"
            )
        entries.append(
            AllowlistEntry(
                path=entry_path,
                rule=rule,
                match=match,
                reason=reason.strip(),
                location=location,
                contains=contains,
                count=count,
            )
        )
    return tuple(entries)


def load_baseline(path: Path) -> dict[str, dict[str, int]]:
    return _parse_baseline(path.read_text(encoding="utf-8"), str(path))


def _parse_baseline(text: str, path: str) -> dict[str, dict[str, int]]:
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: baseline must be a JSON object")
    baseline: dict[str, dict[str, int]] = {}
    for file_path, counts in raw.items():
        if not isinstance(file_path, str) or not isinstance(counts, dict):
            raise ValueError(f"{path}: invalid baseline entry for {file_path!r}")
        file_counts: dict[str, int] = {}
        for rule_id, count in counts.items():
            if (
                not isinstance(rule_id, str)
                or not isinstance(count, int)
                or isinstance(count, bool)
                or count < 1
            ):
                raise ValueError(
                    f"{path}: invalid baseline count for {file_path}/{rule_id!r}: {count!r}"
                )
            file_counts[rule_id] = count
        if file_counts:
            baseline[file_path] = file_counts
    return baseline


def mask_inline_code(text: str) -> str:
    """Replace backtick-wrapped inline code spans with spaces of equal length."""
    return _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), text)


def _is_non_english_locale(relative: str) -> bool:
    name = Path(relative).name
    return (
        name.startswith("strings.")
        and name.endswith(".toml")
        and name != "strings.en.toml"
    )


def scan_text(
    text: str,
    *,
    path: str,
    scope: str,
    line: int,
    rules: Sequence[Rule],
    context: str | None = None,
    location: str = "",
    mask_code: bool = True,
) -> list[Finding]:
    searchable = mask_inline_code(text) if mask_code else text
    context_text = context if context is not None else text
    non_english = _is_non_english_locale(path)
    snippet = " ".join(text.strip().split())
    if len(snippet) > 160:
        snippet = snippet[:157] + "..."
    findings: list[Finding] = []
    for rule in rules:
        if scope not in rule.scopes:
            continue
        if non_english and rule.english_only:
            continue
        if rule.context_pattern is not None and not rule.context_pattern.search(
            context_text
        ):
            continue
        excluded_spans: list[tuple[int, int]] = []
        if rule.exclude_patterns:
            for exclude_re in rule.exclude_patterns:
                excluded_spans.extend(m.span() for m in exclude_re.finditer(searchable))
        for match in rule.pattern.finditer(searchable):
            start, end = match.span()
            if any(
                ex_start <= start and end <= ex_end
                for ex_start, ex_end in excluded_spans
            ):
                continue
            findings.append(
                Finding(
                    path=path,
                    scope=scope,
                    line=line,
                    rule=rule.id,
                    match=match.group(0),
                    snippet=snippet,
                    replacement=rule.replacement,
                    location=location,
                )
            )
    return findings


def _toml_key_lines(source: str) -> dict[str, int]:
    lines: dict[str, int] = {}
    for lineno, raw_line in enumerate(source.splitlines(), 1):
        match = _TOML_KEY_RE.match(raw_line)
        if match:
            lines.setdefault(match[1], lineno)
    return lines


def _iter_toml_strings(
    data: Mapping[str, Any], prefix: str = ""
) -> Iterator[tuple[str, str]]:
    for key, value in data.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, str):
            yield full_key, value
        elif isinstance(value, Mapping):
            yield from _iter_toml_strings(value, full_key)


def scan_toml_file(
    path: Path, *, relative: str, scope: str, rules: Sequence[Rule]
) -> list[Finding]:
    raw = path.read_text(encoding="utf-8")
    key_lines = _toml_key_lines(raw)
    data = cast(Mapping[str, Any], tomllib.loads(raw))
    findings: list[Finding] = []
    for key, value in _iter_toml_strings(data):
        lineno = key_lines.get(key, 1)
        findings.extend(
            scan_text(
                value,
                path=relative,
                scope=scope,
                line=lineno,
                rules=rules,
                context=f"{key} {value}",
                location=key,
            )
        )
    return findings


def scan_markdown_file(
    path: Path, *, relative: str, scope: str, rules: Sequence[Rule]
) -> list[Finding]:
    text = path.read_text(encoding="utf-8")
    findings: list[Finding] = []
    in_fence = ""
    for lineno, line in enumerate(text.splitlines(), 1):
        if match := re.match(r"^\s*(`{3,}|~{3,})(.*)$", line):
            delimiter, suffix = match.groups()
            if not in_fence:
                in_fence = delimiter
            elif (
                delimiter[0] == in_fence[0]
                and len(delimiter) >= len(in_fence)
                and not suffix.strip()
            ):
                in_fence = ""
            continue
        if in_fence:
            continue
        findings.extend(
            scan_text(
                line,
                path=relative,
                scope=scope,
                line=lineno,
                rules=rules,
                context=f"{relative} {line}",
            )
        )
    return findings


def scan_python_help_file(
    path: Path, *, relative: str, scope: str, rules: Sequence[Rule]
) -> list[Finding]:
    with tokenize.open(path) as stream:
        source = stream.read()
    tree = ast.parse(source, filename=relative)
    findings: list[Finding] = []
    nodes: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            nodes.append(
                (getattr(node, "lineno", 1), getattr(node, "col_offset", 0), node.value)
            )
    nodes.sort(key=lambda item: (item[0], item[1]))
    for base_line, _, value in nodes:
        full_context = f"{relative} {value}"
        for offset, line_text in enumerate(value.splitlines() or [""]):
            findings.extend(
                scan_text(
                    line_text,
                    path=relative,
                    scope=scope,
                    line=base_line + offset,
                    rules=rules,
                    context=full_context,
                )
            )
    return findings


def target_files(root: Path, *, all_locales: bool = False) -> list[tuple[str, str]]:
    """Return sorted (relative_posix_path, scope) pairs to scan."""
    targets: list[tuple[str, str]] = []

    def add(path: Path, scope: str) -> None:
        if not path.is_file():
            return
        rel = path.relative_to(root).as_posix()
        if scope == "docs" and rel in EXCLUDED_DOC_PATHS:
            return
        targets.append((rel, scope))

    # GUI locale tables (English by default; --all-locales adds de/fr/pt-BR).
    locale_glob = "strings.*.toml" if all_locales else "strings.en.toml"
    for folder in (
        root / "gui" / "resources" / "BuiltinStrings",
        root / "gui" / "examples" / "WGSExtract" / "strings",
    ):
        if folder.is_dir():
            for path in sorted(folder.glob(locale_glob)):
                add(path, "gui-strings")

    # CLI help strings, command summaries, help topics and API specs.
    cli_dirs = (
        root / "src" / "wgsextract_cli" / "api",
        root / "src" / "wgsextract_cli" / "cli" / "registration",
        root / "src" / "wgsextract_cli" / "commands" / "_help_catalog",
        root / "src" / "wgsextract_cli" / "commands" / "_messages",
        root / "src" / "wgsextract_cli" / "core" / "command_messages",
    )
    for folder in cli_dirs:
        if folder.is_dir():
            for path in sorted(folder.rglob("*.py")):
                add(path, "cli-help")
    for single in (
        root / "src" / "wgsextract_cli" / "cli" / "help.py",
        root / "src" / "wgsextract_cli" / "cli" / "help_topics.py",
        root / "src" / "wgsextract_cli" / "commands" / "_help_topics.py",
        root / "src" / "wgsextract_cli" / "commands" / "registry.py",
        root / "src" / "wgsextract_cli" / "core" / "messages.py",
    ):
        add(single, "cli-help")

    # User docs.
    add(root / "README.md", "docs")
    add(root / "docs" / "data" / "configuration-guide.md", "docs")
    for folder in (root / "docs", root / "gui" / "docs"):
        if folder.is_dir():
            for path in sorted(folder.glob("*.md")):
                add(path, "docs")

    # Website sources.
    site_dir = root / "site_src"
    if site_dir.is_dir():
        for pattern in ("*.md", "*.html", "static/*.js"):
            for path in sorted(site_dir.glob(pattern)):
                add(path, "site")
        add(site_dir / "abbr.toml", "site")

    # Deduplicate while preserving deterministic order.
    return sorted(dict.fromkeys(targets))


def scan_repository(
    root: Path, rules: Sequence[Rule], *, all_locales: bool = False
) -> list[Finding]:
    findings: list[Finding] = []
    for relative, scope in target_files(root, all_locales=all_locales):
        path = root / relative
        if path.suffix == ".toml":
            findings.extend(
                scan_toml_file(path, relative=relative, scope=scope, rules=rules)
            )
        elif path.suffix == ".py":
            findings.extend(
                scan_python_help_file(path, relative=relative, scope=scope, rules=rules)
            )
        else:
            findings.extend(
                scan_markdown_file(path, relative=relative, scope=scope, rules=rules)
            )
    return findings


def _entry_matches(entry: AllowlistEntry, finding: Finding) -> bool:
    if entry.path != finding.path or entry.rule != finding.rule:
        return False
    if entry.match.lower() != finding.match.lower():
        return False
    if entry.location and entry.location != finding.location:
        return False
    if entry.contains and entry.contains not in finding.snippet:
        return False
    return True


def apply_allowlist(
    findings: Sequence[Finding], allowlist: Sequence[AllowlistEntry]
) -> tuple[list[Finding], list[str]]:
    """Filter reviewed exceptions and return (remaining_findings, stale_errors)."""
    remaining_budget = [entry.count for entry in allowlist]
    remaining: list[Finding] = []
    for finding in findings:
        matched_index: int | None = None
        for index, entry in enumerate(allowlist):
            if remaining_budget[index] > 0 and _entry_matches(entry, finding):
                matched_index = index
                break
        if matched_index is not None:
            remaining_budget[matched_index] -= 1
        else:
            remaining.append(finding)

    stale_errors: list[str] = []
    for entry, unused in zip(allowlist, remaining_budget, strict=True):
        if unused > 0:
            used = entry.count - unused
            loc = f" ({entry.location})" if entry.location else ""
            action = f"lower count to {used}" if used else "remove the entry"
            stale_errors.append(
                f"{entry.path}{loc}: stale allowlist entry for [{entry.rule}] "
                f"{entry.match!r}: matched {used} of {entry.count}; {action}"
            )
    return remaining, stale_errors


def count_by_file_and_rule(findings: Iterable[Finding]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for finding in findings:
        by_rule = counts.setdefault(finding.path, {})
        by_rule[finding.rule] = by_rule.get(finding.rule, 0) + 1
    return {
        path: dict(sorted(by_rule.items())) for path, by_rule in sorted(counts.items())
    }


def check_ratchet(
    findings: Sequence[Finding], baseline: Mapping[str, Mapping[str, int]]
) -> list[str]:
    """Compare unallowlisted findings against the ratchet baseline."""
    grouped: dict[tuple[str, str], list[Finding]] = defaultdict(list)
    for finding in findings:
        grouped[(finding.path, finding.rule)].append(finding)

    errors: list[str] = []
    for (path, rule), items in sorted(grouped.items()):
        allowed = baseline.get(path, {}).get(rule, 0)
        if len(items) > allowed:
            errors.append(
                f"{path}: {len(items)} violation(s) of [{rule}] (baseline {allowed}); "
                f"use {items[0].replacement}"
            )
            for item in items:
                where = f"{item.path}:{item.line}"
                if item.location:
                    where += f" ({item.location})"
                errors.append(f"  {where}: {item.match!r} in {item.snippet!r}")

    for path, rules_map in sorted(baseline.items()):
        for rule, allowed in sorted(rules_map.items()):
            observed = len(grouped.get((path, rule), ()))
            if observed < allowed:
                action = f"lower to {observed}" if observed else "remove the entry"
                errors.append(
                    f"{path}: stale baseline for [{rule}]: {observed} violation(s) "
                    f"(baseline {allowed}); {action}"
                )
    return errors


def check_baseline_monotonic(
    previous: Mapping[str, Mapping[str, int]],
    current: Mapping[str, Mapping[str, int]],
) -> list[str]:
    """Require every path/rule count to stay the same or shrink."""
    errors: list[str] = []
    for path, rules_map in sorted(current.items()):
        for rule, count in sorted(rules_map.items()):
            prev_count = previous.get(path, {}).get(rule, 0)
            if count > prev_count:
                errors.append(
                    f"{path}: baseline for [{rule}] grew from {prev_count} to {count}"
                )
    return errors


def _previous_baseline(root: Path, source: str) -> dict[str, dict[str, int]] | None:
    if not source.startswith("git:"):
        return load_baseline(Path(source))

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=root, encoding="utf-8")

    rev = git(
        "rev-parse", "--verify", "--end-of-options", source[4:] + "^{commit}"
    ).strip()
    if not git("ls-tree", rev, "--", BASELINE.as_posix()):
        # The rollout commit introduces the baseline; only a verified base tree
        # without the file can bootstrap. Bad refs and unreadable blobs fail.
        print(
            f"Terminology baseline is new relative to {rev[:12]}; checking current counts only."
        )
        return None
    blob = f"{rev}:{BASELINE.as_posix()}"
    return _parse_baseline(git("cat-file", "blob", blob), blob)


def format_report(
    findings: Sequence[Finding],
    *,
    allowlisted_count: int = 0,
    top_n: int = 15,
) -> str:
    by_rule: Counter[str] = Counter(f.rule for f in findings)
    by_scope: Counter[str] = Counter(f.scope for f in findings)
    by_file: Counter[str] = Counter(f.path for f in findings)

    lines = [
        f"Total unallowlisted violations: {len(findings)} "
        f"(reviewed allowlist exceptions: {allowlisted_count})",
        "",
        "By scope:",
    ]
    for scope, count in sorted(by_scope.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"  {scope}: {count}")
    lines.append("")
    lines.append("By rule:")
    for rule, count in sorted(by_rule.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"  {rule}: {count}")
    lines.append("")
    lines.append(f"Top {top_n} files:")
    for path, count in sorted(by_file.items(), key=lambda item: (-item[1], item[0]))[
        :top_n
    ]:
        lines.append(f"  {count:3d}  {path}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    parser.add_argument(
        "--report",
        action="store_true",
        help="Print counts by scope, rule and top offending files without failing.",
    )
    parser.add_argument(
        "--all-locales",
        action="store_true",
        help="Include non-English GUI locale tables (de, fr, pt-BR) in the scan.",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Rewrite scripts/check_terminology_baseline.json from current findings.",
    )
    parser.add_argument(
        "--check-shrink-from",
        help="Require shrink-only changes relative to a JSON file or git:<base-ref>.",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    rules = load_rules(root)
    allowlist_path = root / ALLOWLIST
    allowlist = load_allowlist(allowlist_path) if allowlist_path.is_file() else ()
    raw_findings = scan_repository(root, rules, all_locales=args.all_locales)
    findings, stale_allowlist = apply_allowlist(raw_findings, allowlist)
    allowlisted_count = len(raw_findings) - len(findings)

    if args.report:
        print(format_report(findings, allowlisted_count=allowlisted_count))
        if stale_allowlist and not args.all_locales:
            print("\nStale allowlist entries:")
            print(*stale_allowlist, sep="\n")
        return 0

    if args.update_baseline:
        if args.all_locales:
            parser.error("--update-baseline cannot be combined with --all-locales")
        new_baseline = count_by_file_and_rule(findings)
        (root / BASELINE).write_text(
            json.dumps(new_baseline, indent=2) + "\n", encoding="utf-8"
        )
        total = sum(sum(r.values()) for r in new_baseline.values())
        print(
            f"Wrote {BASELINE.as_posix()} ({total} violation(s) across {len(new_baseline)} file(s))."
        )
        return 0

    baseline_path = root / BASELINE
    baseline = load_baseline(baseline_path) if baseline_path.is_file() else {}
    errors: list[str] = []
    if not args.all_locales:
        errors.extend(stale_allowlist)
        errors.extend(check_ratchet(findings, baseline))
    else:
        for item in findings:
            where = f"{item.path}:{item.line}"
            if item.location:
                where += f" ({item.location})"
            errors.append(
                f"{where}: [{item.rule}] {item.match!r} -> {item.replacement}"
            )

    if args.check_shrink_from is not None:
        if not baseline_path.is_file():
            errors.append(
                f"{BASELINE} is required (use an empty object when no counts remain)."
            )
        previous = _previous_baseline(root, args.check_shrink_from)
        if previous is not None:
            errors.extend(check_baseline_monotonic(previous, baseline))

    if errors:
        print(
            "User-facing text broke docs/terminology.md or docs/ai-isms.md rules:",
            file=sys.stderr,
        )
        print(*errors, sep="\n", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
