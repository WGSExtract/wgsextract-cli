"""Slice 5 tests: central data-protection, destructive, Y-DNA sex-gate & cohort privacy policy."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from wgsextract_cli.core.settings_schema import ServerSettings, Settings
from wgsextract_cli.core.y_lineage_gate import Y_LINEAGE_COMMANDS
from wgsextract_cli.policy import (
    beacon_sensitive_warning,
    cohort_disclosure_floor,
    cohort_disclosure_policy,
    conversion_required_code,
    conversion_required_status,
    default_policy_root,
    destructive_disabled_code,
    destructive_policy,
    effective_cohort_minimums,
    filesystem_protection_policy,
    is_deletable_origin,
    is_y_lineage_command,
    is_y_lineage_operation,
    is_y_sex_blocking_confidence,
    lab_file_protected_code,
    lab_file_protected_text,
    online_only_policy,
    protection_policy,
    y_dna_gate_mode_for_command,
    y_dna_sex_gate_policy,
)
from wgsextract_cli.server.path_guard import PathGuard


def test_destructive_and_lab_original_protection_rules() -> None:
    prot = protection_policy()
    dest = destructive_policy()
    assert dest == prot.destructive
    assert dest.default_allow_destructive is False
    assert dest.default_allow_reference_removal is False
    assert dest.default_allow_removals is False
    assert dest.forbid_destructive_one_click_rerun is True

    assert destructive_disabled_code() == "destructive"
    assert lab_file_protected_code() == "lab_file_protected"
    assert conversion_required_code() == "conversion_required"
    assert conversion_required_status() == "equivalent"

    assert is_deletable_origin("generated") is True
    for protected in ("lab", "original", "", None, "unknown"):
        assert is_deletable_origin(protected) is False

    # Settings schema & PathGuard defaults stay aligned with protection.json.
    server_defaults = ServerSettings()
    assert server_defaults.allow_removals is dest.default_allow_removals
    assert (
        server_defaults.allow_reference_removal is dest.default_allow_reference_removal
    )
    guard = PathGuard([])
    assert guard.allow_destructive is dest.default_allow_destructive
    assert guard.allow_reference_removal is dest.default_allow_reference_removal

    # Online-only and filesystem protection defaults.
    oo = online_only_policy()
    assert oo.default_allow_online_only is False
    assert oo.refusal_code == "file_online_only"
    assert oo.reference_unconfirmed_code == "reference_unconfirmed"
    assert oo.refusal_http_status == 409
    assert oo.require_sha256_digest_binding is True

    fs = filesystem_protection_policy()
    assert fs.refuse_symlink_escape is True
    assert fs.refuse_unc_network_paths is True

    # Localized lab-original protection text across all 4 locales.
    for locale in ("en", "de", "fr", "pt-BR"):
        text = lab_file_protected_text(locale=locale)
        assert text.strip(), f"empty lab_file_protected text for {locale}"
    assert lab_file_protected_text(locale="en") == (
        "Lab and original files are never deleted."
    )


def test_y_dna_sex_gate_asymmetry_owner_approved_7() -> None:
    gate = y_dna_sex_gate_policy()
    assert gate.block_code == "no_y_chromosome"
    assert gate.forced_warning_code == "y_sex_forced"
    assert gate.unknown_warning_code == "y_sex_unknown"
    assert gate.extract_female_warning_code == "sample_female"
    assert gate.extract_skipped_warning_code == "sex_check_skipped"
    assert Y_LINEAGE_COMMANDS == frozenset(gate.block_unless_forced_commands)

    for cmd in ("lineage y", "lineage y-str", "lineage y-private"):
        assert is_y_lineage_command(cmd) is True
        assert y_dna_gate_mode_for_command(cmd) == "block_unless_forced"
    for op in ("lineage/y", "lineage/y-str", "lineage/y-private"):
        assert is_y_lineage_operation(op) is True

    assert is_y_lineage_command("lineage mt") is False
    assert is_y_lineage_operation("lineage/mt") is False

    # Owner-approved #7: reads extract --target y/ymt stays warn_only.
    for target in ("y", "ymt", "Y", "YMT", None):
        assert y_dna_gate_mode_for_command("extract", target=target) == "warn_only"
    assert y_dna_gate_mode_for_command("extract", target="mt") == "none"
    assert y_dna_gate_mode_for_command("lineage mt") == "none"

    assert is_y_sex_blocking_confidence("high") is True
    assert is_y_sex_blocking_confidence("medium") is True
    assert is_y_sex_blocking_confidence("low", declared=True) is True
    assert is_y_sex_blocking_confidence("low", declared=False) is False
    assert is_y_sex_blocking_confidence("", declared=False) is False


def test_cohort_disclosure_defaults_and_regional_floors_owner_approved_8(
    tmp_path: Path,
) -> None:
    defaults = cohort_disclosure_policy(region="default")
    assert defaults.min_samples == 21
    assert defaults.min_allele_count == 10
    assert defaults.min_carriers == 10
    assert defaults.min_relatedness == 0.09
    assert defaults.beacon_refuse_below_minimums is True
    assert cohort_disclosure_floor(region="default") is None

    # Settings schema defaults stay wired to protection.json.
    cfg = Settings()
    assert cfg.cohort_min_samples == 21
    assert cfg.cohort_min_allele_count == 10
    assert cfg.cohort_min_carriers == 10
    assert cfg.cohort_min_relatedness == 0.09

    # Without a regional floor, explicit user/config overrides are honored.
    custom = effective_cohort_minimums(
        min_samples=4,
        min_allele_count=2,
        min_carriers=2,
        min_relatedness=0.05,
        region="default",
    )
    assert custom.min_samples == 4
    assert custom.min_allele_count == 2
    assert custom.min_carriers == 2
    assert custom.min_relatedness == 0.05

    # Localized Beacon warning across all 4 locales.
    for locale in ("en", "de", "fr", "pt-BR"):
        assert beacon_sensitive_warning(locale=locale).strip()
    assert beacon_sensitive_warning(locale="en") == (
        "Beacon aggregates are sensitive; meeting minimums does not make them "
        "anonymous or approve sharing."
    )

    # Custom regional overlay with stricter cohort_disclosure_floor clamps defaults AND overrides.
    custom_root = tmp_path / "policy"
    shutil.copytree(default_policy_root(), custom_root)
    eu_path = custom_root / "regions" / "EU.json"
    eu_doc = json.loads(eu_path.read_text(encoding="utf-8"))
    eu_doc["cohort_disclosure_floor"] = {
        "min_samples": 30,
        "min_allele_count": 15,
        "min_carriers": 12,
        "min_relatedness": 0.12,
    }
    eu_path.write_text(json.dumps(eu_doc, indent=2) + "\n", encoding="utf-8")

    eu_defaults = cohort_disclosure_policy(region="EU", policy_root=custom_root)
    assert eu_defaults.min_samples == 30
    assert eu_defaults.min_allele_count == 15
    assert eu_defaults.min_carriers == 12
    assert eu_defaults.min_relatedness == 0.12

    clamped = effective_cohort_minimums(
        min_samples=5,
        min_allele_count=3,
        min_carriers=4,
        min_relatedness=0.05,
        region="EU",
        policy_root=custom_root,
    )
    assert clamped.min_samples == 30
    assert clamped.min_allele_count == 15
    assert clamped.min_carriers == 12
    assert clamped.min_relatedness == 0.12

    higher = effective_cohort_minimums(
        min_samples=50,
        region="EU",
        policy_root=custom_root,
    )
    assert higher.min_samples == 50
    assert higher.min_allele_count == 15
