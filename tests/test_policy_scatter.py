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
