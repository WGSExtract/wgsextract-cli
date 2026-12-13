"""Slice 6 tests: fast policy scatter-prevention lint check."""

from __future__ import annotations

from pathlib import Path

from scripts.check_policy_scatter import (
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
