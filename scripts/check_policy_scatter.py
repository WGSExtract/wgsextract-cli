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
import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

ROOT = Path(__file__).resolve().parents[1]

_REPARSE_TAG_NAME_SURROGATE_BIT = 0x20000000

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
    # Audited per-file maximum match counts (ratcheted: adding a new occurrence fails).
    allowlisted_counts: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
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
        allowlisted_counts=MappingProxyType(
            {
                # Public mypy ErrorCode Literal union enumerating docs/error-codes.md headings.
                "src/wgsextract_cli/core/errors.py": 1,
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
        allowlisted_counts=MappingProxyType(
            {
                # Central HTTP/auth header emitters consuming policy.limits.csp.*
                "daemon/internal/auth/guard.go": 1,
                "daemon/internal/server/routes_assets.go": 1,
                "daemon/internal/server/routes_next_files.go": 1,
                # Standalone offline HTML export <meta> templates (no server context).
                "src/wgsextract_cli/core/microarray/raw_compare_render.py": 1,
                "src/wgsextract_cli/core/microarray/raw_info_render.py": 1,
                "src/wgsextract_cli/core/microarray/raw_merge_render.py": 1,
                "src/wgsextract_cli/core/result_card.py": 1,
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
        allowlisted_counts=MappingProxyType(
            {
                # Existing CLI help/API schema metadata & report schema literals (ratcheted: no new sites).
                "gui/next/src/tools/pgs-recipe.ts": 1,
                "src/wgsextract_cli/api/_specs/health/_typing_specs.py": 3,
                "src/wgsextract_cli/api/_specs/health/clinical.py": 2,
                "src/wgsextract_cli/api/_specs/health/panel.py": 1,
                "src/wgsextract_cli/api/health.py": 1,
                "src/wgsextract_cli/commands/_help_catalog/health.py": 1,
                "src/wgsextract_cli/commands/_messages/ancestry.py": 1,
                "src/wgsextract_cli/commands/_messages/health.py": 2,
                "src/wgsextract_cli/commands/health/acmg.py": 2,
                "src/wgsextract_cli/core/personal_report/__init__.py": 1,
                "src/wgsextract_cli/core/personal_report/genotyping.py": 1,
                "src/wgsextract_cli/core/personal_report/variant_sections.py": 1,
                "src/wgsextract_cli/core/report_documents.py": 3,
                "src/wgsextract_cli/core/smn_evidence.py": 1,
                "src/wgsextract_cli/core/variant_table.py": 1,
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


def _is_reparse_link(info: os.stat_result) -> bool:
    """Return True for symlinks, Windows junctions, or unknown reparse links."""
    if stat.S_ISLNK(info.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if not (getattr(info, "st_file_attributes", 0) & reparse_flag):
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    return tag == 0 or bool(tag & _REPARSE_TAG_NAME_SURROGATE_BIT)


def _lstat_no_link(path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if _is_reparse_link(info):
        return None
    return info


def _read_regular_file_in_root(root: Path, rel_posix: str) -> str | None:
    """Read a regular file inside ``root`` without following symlinks or junctions."""
    if not rel_posix or rel_posix.startswith("/") or "\\" in rel_posix:
        return None
    parts = rel_posix.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None

    cloexec = getattr(os, "O_CLOEXEC", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    if os.open in os.supports_dir_fd and o_directory and o_nofollow:
        dir_fd = -1
        file_fd = -1
        try:
            dir_fd = os.open(root, os.O_RDONLY | o_directory | cloexec)
            for seg in parts[:-1]:
                next_fd = os.open(
                    seg, os.O_RDONLY | o_directory | o_nofollow | cloexec, dir_fd=dir_fd
                )
                os.close(dir_fd)
                dir_fd = next_fd
            leaf = parts[-1]
            pre = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
            if _is_reparse_link(pre) or not stat.S_ISREG(pre.st_mode):
                return None
            file_fd = os.open(
                leaf, os.O_RDONLY | o_nofollow | o_nonblock | cloexec, dir_fd=dir_fd
            )
            st = os.fstat(file_fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            with os.fdopen(file_fd, "rb") as stream:
                file_fd = -1
                return stream.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        finally:
            if file_fd >= 0:
                os.close(file_fd)
            if dir_fd >= 0:
                os.close(dir_fd)

    # Windows / non-dir_fd fallback: validate every path component via lstat + reparse check.
    cur = root
    for seg in parts[:-1]:
        cur = cur / seg
        info = _lstat_no_link(cur)
        if info is None or not stat.S_ISDIR(info.st_mode):
            return None
    cur = cur / parts[-1]
    leaf_info = _lstat_no_link(cur)
    if leaf_info is None or not stat.S_ISREG(leaf_info.st_mode):
        return None
    file_fd = -1
    try:
        file_fd = os.open(cur, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        st = os.fstat(file_fd)
        if _is_reparse_link(st) or not stat.S_ISREG(st.st_mode):
            return None
        with os.fdopen(file_fd, "rb") as stream:
            file_fd = -1
            return stream.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        if file_fd >= 0:
            os.close(file_fd)


def iter_runtime_source_files(
    root: Path = ROOT, scan_roots: Sequence[str] = SCAN_ROOTS
) -> Iterable[tuple[str, Path]]:
    """Yield ``(rel_posix, path)`` for regular runtime source files inside ``root``.

    Never follows directory or file symlinks or Windows junctions/reparse links.
    """
    for base_name in scan_roots:
        base_dir = root / base_name
        base_info = _lstat_no_link(base_dir)
        if base_info is None or not stat.S_ISDIR(base_info.st_mode):
            continue
        stack = [base_dir]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as listing:
                    entries = sorted(listing, key=lambda item: item.name)
            except OSError:
                continue
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if _is_reparse_link(info):
                    continue
                entry_path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    if entry.name in SKIP_DIR_NAMES:
                        continue
                    rel_dir = entry_path.relative_to(root).as_posix() + "/"
                    if rel_dir.startswith(SKIP_PATH_PREFIXES) or rel_dir.startswith(
                        CENTRAL_POLICY_PREFIXES
                    ):
                        continue
                    stack.append(entry_path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if entry_path.suffix not in CODE_SUFFIXES:
                    continue
                rel_posix = entry_path.relative_to(root).as_posix()
                if (
                    is_central_policy_path(rel_posix)
                    or rel_posix.startswith(SKIP_PATH_PREFIXES)
                    or _is_test_file(rel_posix, entry.name)
                ):
                    continue
                yield rel_posix, entry_path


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
        if rule.hints:
            if lower_text is None:
                lower_text = text.lower()
            if not any(hint in lower_text for hint in rule.hints):
                continue
        matches = list(rule.pattern.finditer(text))
        if not matches:
            continue
        allowed = rule.allowlisted_counts.get(rel_posix, 0)
        if len(matches) <= allowed:
            continue
        if lines is None:
            lines = text.splitlines()
        if allowed == 0:
            seen_lines: set[int] = set()
            for match in matches:
                line_no = text.count("\n", 0, match.start()) + 1
                if line_no in seen_lines:
                    continue
                seen_lines.add(line_no)
                violations.append(
                    ScatterViolation(
                        path=rel_posix,
                        line_number=line_no,
                        rule_id=rule.rule_id,
                        line=lines[line_no - 1],
                        guidance=rule.guidance,
                    )
                )
        else:
            guidance = (
                f"{rule.guidance} "
                f"(found {len(matches)} occurrences; allowlisted max {allowed})"
            )
            for match in matches[allowed:]:
                line_no = text.count("\n", 0, match.start()) + 1
                violations.append(
                    ScatterViolation(
                        path=rel_posix,
                        line_number=line_no,
                        rule_id=rule.rule_id,
                        line=lines[line_no - 1],
                        guidance=guidance,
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
    for rel_posix, _path in iter_runtime_source_files(root, scan_roots):
        text = _read_regular_file_in_root(root, rel_posix)
        if text is None:
            continue
        violations.extend(scan_text(rel_posix, text, rules=rules))
    violations.sort(key=lambda item: (item.path, item.line_number, item.rule_id))
    return violations


def find_stale_allowlist_entries(
    root: Path = ROOT,
    *,
    rules: Sequence[ScatterRule] = RULES,
) -> list[str]:
    """Return any allowlisted entries that no longer exist, are links/non-regular, or have stale counts."""
    stale: list[str] = []
    for rule in rules:
        for rel_posix, allowed_count in sorted(rule.allowlisted_counts.items()):
            text = _read_regular_file_in_root(root, rel_posix)
            if text is None:
                stale.append(
                    f"{rule.rule_id}: {rel_posix} (file missing or not a regular file inside checkout)"
                )
                continue
            actual = len(list(rule.pattern.finditer(text)))
            if actual == 0:
                stale.append(f"{rule.rule_id}: {rel_posix} (pattern no longer present)")
            elif actual < allowed_count:
                stale.append(
                    f"{rule.rule_id}: {rel_posix} "
                    f"(allowlisted count {allowed_count} exceeds actual {actual})"
                )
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
