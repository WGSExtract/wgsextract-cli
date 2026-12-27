"""Slice 6 tests: fast policy scatter-prevention lint check."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from types import MappingProxyType

import pytest

from scripts.check_policy_scatter import (
    ScatterRule,
    find_stale_allowlist_entries,
    is_central_policy_path,
    scan_repository,
    scan_text,
)

# The scanner walks src/, gui/ and daemon/ out of the test selector's sight.
REPOSITORY_GUARD = True


def test_repository_has_zero_policy_scatter_violations() -> None:
    violations = scan_repository()
    assert violations == [], "\n".join(item.format() for item in violations)


def test_scatter_allowlist_has_no_stale_entries() -> None:
    stale = find_stale_allowlist_entries()
    assert stale == [], "\n".join(stale)


def test_central_policy_group_is_exempt_from_scatter_rules() -> None:
    sample = (
        'DISCLAIMER = "Research use only; not a diagnosis. CLIA/CAP test."\n'
        'URL = "https://hirisplex.erasmusmc.nl/"\n'
        'CODE = "lab_file_protected"\n'
        'YCODE = "no_y_chromosome"\n'
        'HEADER = "Content-Security-Policy"\n'
    )
    for rel in (
        "policy/defaults/clinical.json",
        "src/wgsextract_cli/policy/clinical.py",
        "daemon/internal/policy/protection.go",
        "gui/app/shared/policy.ts",
    ):
        assert is_central_policy_path(rel) is True
        assert scan_text(rel, sample) == []


@pytest.mark.parametrize(
    "assignment",
    [
        "maxOwnershipDepth = 3",
        "maxOwnershipFolders = 2_000",
        "MaxOwnershipBytes int64 = 16 << 20",
        "ownershipTimeout := 2 * time.Second",
        "ownershipTimeout = time.Second * 2",
        "maxOwnershipBytes = int64(16 << 20)",
        "max_ownership_depth: int = 3",
        "const maxOwnershipDepth: number = 3",
        "MaxOwnershipDepth: 3",
        "OwnershipTimeoutSeconds: (time.Second) * (2)",
    ],
)
def test_scatter_rejects_duplicate_library_ownership_limits(assignment: str) -> None:
    rel = "daemon/internal/library/ownership.go"
    assert [violation.rule_id for violation in scan_text(rel, assignment)] == [
        "hardcoded_library_ownership_limit"
    ]


@pytest.mark.parametrize(
    "assignment",
    [
        "maxOwnershipDepth = libraryLimits.MaxOwnershipDepth",
        "max_ownership_depth: int = limits.max_ownership_depth",
        "const maxOwnershipDepth: number = policy.library.max_ownership_depth",
        "OwnershipTimeout: time.Duration(limits.OwnershipTimeoutSeconds) * time.Second",
    ],
)
def test_scatter_allows_policy_backed_library_ownership_limits(assignment: str) -> None:
    assert scan_text("daemon/internal/library/ownership.go", assignment) == []


def test_scatter_rules_catch_newly_added_scattered_patterns(tmp_path: Path) -> None:
    src_file = tmp_path / "src" / "wgsextract_cli" / "commands" / "new_feature.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text(
        "\n".join(
            [
                'DISCLAIMER = "Research only; not a diagnosis."',
                'NOTE = "Confirm with a CLIA/CAP laboratory."',
                'DOCS = "https://wgsextract.github.io/wgsextract-cli/"',
                'TOOL = "https://gene.iobio.io/"',
                'ERR = "lab_file_protected"',
                'Y_ERR = "no_y_chromosome"',
                'HDR = "Content-Security-Policy"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    violations = scan_repository(tmp_path)
    rule_ids = {item.rule_id for item in violations}
    assert rule_ids == {
        "hardcoded_disclaimer_constant",
        "hardcoded_not_a_diagnosis",
        "us_clinical_lab_hardcoded",
        "stale_github_io_host",
        "hardcoded_external_tool_url",
        "hardcoded_lab_file_protected",
        "hardcoded_y_sex_gate_code",
        "hardcoded_csp_policy",
    }

    # Policy-backed assignments (calling helpers instead of string literals) are allowed.
    clean_text = (
        "from wgsextract_cli.policy import default_clinical_disclaimer\n"
        'DISCLAIMER = default_clinical_disclaimer("acmg")\n'
    )
    assert scan_text("src/wgsextract_cli/core/clean.py", clean_text) == []


def test_allowlist_ratchet_fails_when_second_occurrence_added(tmp_path: Path) -> None:
    rel = "src/wgsextract_cli/api/health.py"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)

    # One occurrence matches the audited allowlisted count (1): clean and not stale.
    target.write_text('NOTE = "This report is not a diagnosis."\n', encoding="utf-8")
    assert scan_repository(tmp_path) == []

    rule = ScatterRule(
        rule_id="hardcoded_not_a_diagnosis",
        pattern=re.compile(r"\bnot a diagnosis\b", re.IGNORECASE | re.ASCII),
        guidance="Use central policy.",
        allowlisted_counts=MappingProxyType({rel: 1}),
        hints=("not a diagnosis",),
    )
    assert find_stale_allowlist_entries(tmp_path, rules=(rule,)) == []

    # Adding a second prohibited occurrence to the same allowlisted file MUST FAIL!
    target.write_text(
        'NOTE_1 = "This report is not a diagnosis."\n'
        'NOTE_2 = "Second copy: not a diagnosis."\n',
        encoding="utf-8",
    )
    violations = scan_repository(tmp_path, rules=(rule,))
    assert len(violations) == 1
    assert violations[0].path == rel
    assert violations[0].line_number == 2
    assert violations[0].rule_id == "hardcoded_not_a_diagnosis"
    assert "allowlisted max 1" in violations[0].guidance

    # Tightening check: if actual count drops below allowlisted max (2 -> 1), flagged as stale.
    looser_rule = ScatterRule(
        rule_id="hardcoded_not_a_diagnosis",
        pattern=re.compile(r"\bnot a diagnosis\b", re.IGNORECASE | re.ASCII),
        guidance="Use central policy.",
        allowlisted_counts=MappingProxyType({rel: 3}),
        hints=("not a diagnosis",),
    )
    stale = find_stale_allowlist_entries(tmp_path, rules=(looser_rule,))
    assert len(stale) == 1
    assert "exceeds actual 2" in stale[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks and FIFOs")
def test_scatter_scanner_refuses_symlinks_and_nonregular_files(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    src_dir = checkout / "src" / "pkg"
    src_dir.mkdir(parents=True)

    # Outside checkout directory with a violating file.
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "leak.py"
    outside_file.write_text('ERR = "lab_file_protected"\n', encoding="utf-8")

    # Directory symlink and file symlink pointing outside checkout must NOT be followed.
    (src_dir / "linked_dir").symlink_to(outside_dir)
    (src_dir / "linked_file.py").symlink_to(outside_file)
    # Non-regular FIFO with a .py suffix must NOT be opened (would block if opened).
    os.mkfifo(src_dir / "pipe.py")

    assert scan_repository(checkout) == []

    # Stale-allowlist validation must ALSO refuse symlinked allowlist targets.
    rule = ScatterRule(
        rule_id="hardcoded_lab_file_protected",
        pattern=re.compile(r"""["'`]lab_file_protected["'`]""", re.ASCII),
        guidance="Use central policy.",
        allowlisted_counts=MappingProxyType({"src/pkg/linked_file.py": 1}),
    )
    stale = find_stale_allowlist_entries(checkout, rules=(rule,))
    assert len(stale) == 1
    assert "not a regular file" in stale[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd O_NOFOLLOW semantics")
def test_scatter_scanner_refuses_replacement_between_validation_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replacing a validated regular file or directory with a symlink between
    stat/scandir and open must be refused and never read outside checkout."""
    checkout = tmp_path / "checkout"
    pkg_dir = checkout / "src" / "pkg"
    sub_dir = pkg_dir / "sub"
    sub_dir.mkdir(parents=True)
    target_file = pkg_dir / "race.py"
    target_file.write_text('OK = "clean"\n', encoding="utf-8")
    (sub_dir / "inner.py").write_text('OK = "clean"\n', encoding="utf-8")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "leak.py"
    outside_file.write_text('ERR = "lab_file_protected"\n', encoding="utf-8")

    real_open = os.open
    replaced_file = False
    replaced_dir = False

    def racing_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        nonlocal replaced_file, replaced_dir
        if path == "race.py" and "dir_fd" in kwargs and not replaced_file:
            replaced_file = True
            target_file.unlink()
            target_file.symlink_to(outside_file)
        elif path == "sub" and "dir_fd" in kwargs and not replaced_dir:
            replaced_dir = True
            moved = tmp_path / "moved_sub"
            sub_dir.rename(moved)
            sub_dir.symlink_to(outside_dir)
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", racing_open)

    assert scan_repository(checkout) == []
    assert replaced_file is True
    assert replaced_dir is True

    # Also test ancestor replacement after parent dir_fd is opened: because reads
    # stay relative to the held dir_fd, replacing pkg_dir with a symlink to
    # outside_dir cannot redirect the read to outside_dir/still_clean.py.
    clean_file = pkg_dir / "still_clean.py"
    clean_file.write_text('OK = "clean"\n', encoding="utf-8")
    (outside_dir / "still_clean.py").write_text(
        'ERR = "lab_file_protected"\n', encoding="utf-8"
    )
    replaced_ancestor = False
    moved_pkg = tmp_path / "moved_pkg"

    def racing_ancestor_open(
        path: object, flags: int, *args: object, **kwargs: object
    ) -> int:
        nonlocal replaced_ancestor
        if path == "still_clean.py" and "dir_fd" in kwargs and not replaced_ancestor:
            replaced_ancestor = True
            pkg_dir.rename(moved_pkg)
            pkg_dir.symlink_to(outside_dir)
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", racing_ancestor_open)
    assert scan_repository(checkout) == []
    assert replaced_ancestor is True
    # Restore pkg_dir for the stale-allowlist sub-check.
    pkg_dir.unlink()
    moved_pkg.rename(pkg_dir)

    # Also test replacement between stat and open in stale-allowlist validation.
    allowlist_file = pkg_dir / "allow.py"
    allowlist_file.write_text('ERR = "lab_file_protected"\n', encoding="utf-8")
    replaced_allow = False

    def racing_allow_open(
        path: object, flags: int, *args: object, **kwargs: object
    ) -> int:
        nonlocal replaced_allow
        if path == "allow.py" and "dir_fd" in kwargs and not replaced_allow:
            replaced_allow = True
            allowlist_file.unlink()
            allowlist_file.symlink_to(outside_file)
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", racing_allow_open)
    rule = ScatterRule(
        rule_id="hardcoded_lab_file_protected",
        pattern=re.compile(r"""["'`]lab_file_protected["'`]""", re.ASCII),
        guidance="Use central policy.",
        allowlisted_counts=MappingProxyType({"src/pkg/allow.py": 1}),
    )
    stale = find_stale_allowlist_entries(checkout, rules=(rule,))
    assert replaced_allow is True
    assert len(stale) == 1
    assert "not a regular file" in stale[0]
