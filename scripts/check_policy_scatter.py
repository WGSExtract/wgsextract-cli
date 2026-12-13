"""Prevent policy, safety, clinical, legal, and security rules from scattering.

Scans runtime source files under ``src/``, ``gui/``, and ``daemon/`` for
hardcoded policy/safety/legal patterns that belong in the central policy module
group:

- ``policy/``
- ``src/wgsextract_cli/policy/``
- ``daemon/internal/policy/``
- ``gui/app/shared/policy.ts``

Run directly (``python scripts/check_policy_scatter.py``) or via
``tests/test_policy_scatter.py``. Exits 0 when there are no violations and 1
otherwise.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCAN_ROOTS: tuple[str, ...] = ("src", "gui", "daemon")

CODE_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".ts", ".mts", ".js", ".mjs", ".svelte", ".go"}
)

# Central policy module group (the sole canonical home for policy definitions).
CENTRAL_POLICY_PREFIXES: tuple[str, ...] = (
    "policy/",
    "src/wgsextract_cli/policy/",
    "src/wgsextract_cli/assets/policy/",
    "daemon/internal/policy/",
)
CENTRAL_POLICY_FILES: frozenset[str] = frozenset(
    {
        "gui/app/shared/policy.ts",
        "gui/app/shared/generated/policy-bundle.ts",
    }
)

# Non-runtime directories (build outputs, tests, static marketing site, dev mocks).
SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".svelte-kit",
        "__pycache__",
        "dist",
        "node_modules",
        "out",
        "tmp",
    }
)
SKIP_PATH_PREFIXES: tuple[str, ...] = (
    "gui/app/scripts/",
    "gui/app/shared/generated/",
    "gui/app/tests/",
    "gui/app/web/vendor/",
    "gui/devdocs/",
    "gui/docs/",
    "gui/examples/",
    "gui/mockups/",
    "gui/next/dev-mock/",
    "gui/next/tests/",
    "gui/scripts/",
    "gui/site/",
    "gui/site_src/",
)


@dataclass(frozen=True)
class ScatterRule:
    rule_id: str
    pattern: re.Pattern[str]
    guidance: str
    allowlisted_files: frozenset[str] = frozenset()
    # Optional fast lowercase substring hints; if non-empty, a file must contain
    # at least one hint (case-insensitively) before running ``pattern``.
    hints: tuple[str, ...] = ()


RULES: tuple[ScatterRule, ...] = (
    ScatterRule(
        rule_id="us_clinical_lab_hardcoded",
        pattern=re.compile(r"\bCLIA\s*/\s*CAP\b", re.ASCII),
        guidance=(
            "Regional clinical-laboratory accreditation wording (e.g. CLIA/CAP) "
            "must live in policy/regions/*.json, not runtime source files."
        ),
        hints=("clia",),
    ),
    ScatterRule(
        rule_id="stale_github_io_host",
        pattern=re.compile(r"wgsextract\.github\.io", re.IGNORECASE | re.ASCII),
        guidance=(
            "Use canonical wgse.bio URLs from policy/defaults/network_links.json "
            "instead of the stale wgsextract.github.io host."
        ),
        hints=("wgsextract.github.io",),
    ),
    ScatterRule(
        rule_id="hardcoded_external_tool_url",
        pattern=re.compile(
            r"https?://(?:hirisplex\.erasmusmc\.nl|gene\.iobio\.io)\b",
            re.IGNORECASE | re.ASCII,
        ),
        guidance=(
            "External tool URLs belong in policy/defaults/network_links.json "
            "and must be read through the central policy loader."
        ),
        hints=("hirisplex.erasmusmc.nl", "gene.iobio.io"),
    ),
    ScatterRule(
        rule_id="hardcoded_disclaimer_constant",
        pattern=re.compile(
            r"^[ \t]*(?:export\s+const\s+|const\s+|var\s+)?"
            r"(?:DISCLAIMER|ADVISORY|LICENSE_NOTE|TERMS_NOTICE|DISCLOSURE)[ \t]*"
            r"(?::[^=\n]+)?=[ \t]*(?:[\"'`]|r[\"'`])",
            re.MULTILINE | re.ASCII,
        ),
        guidance=(
            "Load DISCLAIMER/ADVISORY/LICENSE_NOTE/TERMS_NOTICE/DISCLOSURE text "
            "from the central policy module instead of hardcoding string literals."
        ),
        hints=("disclaimer", "advisory", "license_note", "terms_notice", "disclosure"),
    ),
    ScatterRule(
        rule_id="hardcoded_lab_file_protected",
        pattern=re.compile(r"""["'`]lab_file_protected["'`]""", re.ASCII),
        guidance=(
            "Read lab_file_protected_code from policy/defaults/protection.json "
            "via the central policy module."
        ),
        hints=("lab_file_protected",),
    ),
    ScatterRule(
        rule_id="hardcoded_y_sex_gate_code",
        pattern=re.compile(
            r"""["'`](?:no_y_chromosome|y_sex_forced|y_sex_unknown)["'`]""",
            re.ASCII,
        ),
        guidance=(
            "Read Y-DNA sex-gate codes from policy/defaults/protection.json "
            "via the central policy module."
        ),
        allowlisted_files=frozenset(
            {
                # Public mypy ErrorCode Literal union enumerating docs/error-codes.md headings.
                "src/wgsextract_cli/core/errors.py",
            }
        ),
        hints=("no_y_chromosome", "y_sex_forced", "y_sex_unknown"),
    ),
    ScatterRule(
        rule_id="hardcoded_csp_policy",
        pattern=re.compile(r"Content-Security-Policy", re.IGNORECASE | re.ASCII),
        guidance=(
            "Content-Security-Policy values belong in policy/defaults/limits.json "
            "and should only be emitted by the central HTTP/auth header guards."
        ),
        allowlisted_files=frozenset(
            {
                # Central HTTP/auth header emitters consuming policy.limits.csp.*
                "daemon/internal/auth/guard.go",
                "daemon/internal/server/routes_next_files.go",
                "gui/app/web/src/server/artifact-stream.ts",
                "gui/app/web/src/server/request-guard.ts",
                "gui/app/web/src/server/routes/assets.ts",
                # Standalone offline HTML export <meta> templates (no server context).
                "src/wgsextract_cli/core/microarray/raw_compare_render.py",
                "src/wgsextract_cli/core/microarray/raw_info_render.py",
                "src/wgsextract_cli/core/microarray/raw_merge_render.py",
                "src/wgsextract_cli/core/result_card.py",
            }
        ),
        hints=("content-security-policy",),
    ),
    ScatterRule(
        rule_id="hardcoded_not_a_diagnosis",
        pattern=re.compile(r"\bnot a diagnosis\b", re.IGNORECASE | re.ASCII),
        guidance=(
            "Clinical non-diagnostic disclaimers belong in policy/defaults/clinical.json "
            "and policy/locales/*.json; do not add new hardcoded 'not a diagnosis' strings."
        ),
        allowlisted_files=frozenset(
            {
                # Existing CLI help/API schema metadata & report schema literals (ratcheted: no new sites).
                "gui/next/src/tools/pgs-recipe.ts",
                "src/wgsextract_cli/api/_specs/health/_typing_specs.py",
                "src/wgsextract_cli/api/_specs/health/clinical.py",
                "src/wgsextract_cli/api/_specs/health/panel.py",
                "src/wgsextract_cli/api/health.py",
                "src/wgsextract_cli/commands/_help_catalog/health.py",
                "src/wgsextract_cli/commands/_messages/ancestry.py",
                "src/wgsextract_cli/commands/_messages/health.py",
                "src/wgsextract_cli/commands/health/acmg.py",
                "src/wgsextract_cli/core/personal_report/__init__.py",
                "src/wgsextract_cli/core/personal_report/genotyping.py",
                "src/wgsextract_cli/core/personal_report/variant_sections.py",
                "src/wgsextract_cli/core/report_documents.py",
                "src/wgsextract_cli/core/smn_evidence.py",
                "src/wgsextract_cli/core/variant_table.py",
            }
        ),
        hints=("not a diagnosis",),
    ),
)


@dataclass(frozen=True)
class ScatterViolation:
    path: str
    line_number: int
    rule_id: str
    line: str
    guidance: str

    def format(self) -> str:
        return (
            f"{self.path}:{self.line_number}: [{self.rule_id}] "
            f"{self.guidance} (matched: {self.line.strip()!r})"
        )


def is_central_policy_path(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` belongs to the central policy module group."""
    return rel_posix in CENTRAL_POLICY_FILES or rel_posix.startswith(
        CENTRAL_POLICY_PREFIXES
    )


def _is_test_file(rel_posix: str, name: str) -> bool:
    return (
        name.endswith("_test.go")
        or name.endswith(".test.ts")
        or name.endswith(".test.mjs")
        or name.endswith(".browser.mjs")
        or rel_posix.startswith("tests/")
    )


def iter_runtime_source_files(
    root: Path = ROOT, scan_roots: Sequence[str] = SCAN_ROOTS
) -> Iterable[tuple[str, Path]]:
    """Yield ``(rel_posix, path)`` for runtime source files outside central policy."""
    for base_name in scan_roots:
        base_dir = root / base_name
        if not base_dir.is_dir():
            continue
        stack = [base_dir]
        while stack:
            current = stack.pop()
            for entry in sorted(current.iterdir(), key=lambda p: p.name):
                if entry.is_dir():
                    if entry.name in SKIP_DIR_NAMES:
                        continue
                    rel_dir = entry.relative_to(root).as_posix() + "/"
                    if rel_dir.startswith(SKIP_PATH_PREFIXES) or rel_dir.startswith(
                        CENTRAL_POLICY_PREFIXES
                    ):
                        continue
                    stack.append(entry)
                    continue
                if entry.suffix not in CODE_SUFFIXES:
                    continue
                rel_posix = entry.relative_to(root).as_posix()
                if (
                    is_central_policy_path(rel_posix)
                    or rel_posix.startswith(SKIP_PATH_PREFIXES)
                    or _is_test_file(rel_posix, entry.name)
                ):
                    continue
                yield rel_posix, entry


def scan_text(
    rel_posix: str,
    text: str,
    *,
    rules: Sequence[ScatterRule] = RULES,
) -> list[ScatterViolation]:
    """Scan one file's text against ``rules`` and return any scatter violations."""
    if is_central_policy_path(rel_posix):
        return []
    lower_text: str | None = None
    violations: list[ScatterViolation] = []
    lines: list[str] | None = None
    for rule in rules:
        if rel_posix in rule.allowlisted_files:
            continue
        if rule.hints:
            if lower_text is None:
                lower_text = text.lower()
            if not any(hint in lower_text for hint in rule.hints):
                continue
        seen_lines: set[int] = set()
        for match in rule.pattern.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            if line_no in seen_lines:
                continue
            seen_lines.add(line_no)
            if lines is None:
                lines = text.splitlines()
            violations.append(
                ScatterViolation(
                    path=rel_posix,
                    line_number=line_no,
                    rule_id=rule.rule_id,
                    line=lines[line_no - 1],
                    guidance=rule.guidance,
                )
            )
    return violations


def scan_repository(
    root: Path = ROOT,
    *,
    scan_roots: Sequence[str] = SCAN_ROOTS,
    rules: Sequence[ScatterRule] = RULES,
) -> list[ScatterViolation]:
    """Scan ``root`` under ``scan_roots`` and return all policy-scatter violations."""
    violations: list[ScatterViolation] = []
    for rel_posix, path in iter_runtime_source_files(root, scan_roots):
        text = path.read_text(encoding="utf-8", errors="replace")
        violations.extend(scan_text(rel_posix, text, rules=rules))
    violations.sort(key=lambda item: (item.path, item.line_number, item.rule_id))
    return violations


def find_stale_allowlist_entries(
    root: Path = ROOT,
    *,
    rules: Sequence[ScatterRule] = RULES,
) -> list[str]:
    """Return any allowlisted entries that no longer exist or no longer match."""
    stale: list[str] = []
    for rule in rules:
        for rel_posix in sorted(rule.allowlisted_files):
            target = root / rel_posix
            if not target.is_file():
                stale.append(f"{rule.rule_id}: {rel_posix} (file missing)")
                continue
            text = target.read_text(encoding="utf-8", errors="replace")
            if rule.pattern.search(text) is None:
                stale.append(f"{rule.rule_id}: {rel_posix} (pattern no longer present)")
    return stale


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check src/, gui/, and daemon/ for scattered policy/safety/legal patterns."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root to scan (defaults to this checkout).",
    )
    args = parser.parse_args(argv)
    violations = scan_repository(args.root)
    stale = find_stale_allowlist_entries(args.root)
    for violation in violations:
        print(violation.format(), file=sys.stderr)
    for item in stale:
        print(f"stale allowlist entry: {item}", file=sys.stderr)
    return 1 if (violations or stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())
