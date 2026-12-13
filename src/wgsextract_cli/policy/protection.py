"""Central data-protection, destructive-action, Y-DNA sex-gate, and cohort-privacy helpers."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from .clinical import configured_policy_region
from .loader import (
    detect_policy_region,
    load_default_policy,
    load_policy,
    normalize_policy_locale,
)
from .models import (
    CohortDisclosureFloor,
    CohortDisclosurePolicy,
    DestructivePolicy,
    FilesystemProtectionPolicy,
    OnlineOnlyPolicy,
    PolicyLocaleCode,
    PolicyRegionCode,
    ProtectionPolicy,
    ResolvedPolicy,
    YDnaSexGatePolicy,
)

YDnaSexGateMode = Literal["block_unless_forced", "warn_only", "none"]


@dataclass(frozen=True)
class EffectiveCohortMinimums:
    """Resolved cohort disclosure thresholds after applying any regional floor."""

    min_samples: int
    min_allele_count: int
    min_carriers: int
    min_relatedness: float


@lru_cache(maxsize=32)
def _cached_resolved_policy(
    region: PolicyRegionCode, locale: PolicyLocaleCode
) -> ResolvedPolicy:
    return load_policy(region=region, locale=locale, os_locale="en")


def resolve_protection_policy(
    *,
    region: str | None = None,
    locale: str | None = "en",
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> ResolvedPolicy:
    """Resolve the active protection policy offline from config.toml and OS locale.

    Resolution cascade: explicit ``region`` -> ``config.toml`` ``policy_region`` ->
    offline OS locale tag (never GeoIP). Defaults ``locale`` to ``"en"`` unless
    callers request ``locale=None`` (OS locale) or a specific tag.
    """
    region_override = configured_policy_region() if region is None else region
    resolved_region = detect_policy_region(os_locale, policy_region=region_override)
    resolved_locale = normalize_policy_locale(os_locale if locale is None else locale)
    if policy_root is not None:
        return load_policy(
            region=resolved_region,
            locale=resolved_locale,
            os_locale="en",
            policy_root=policy_root,
        )
    return _cached_resolved_policy(resolved_region, resolved_locale)


def protection_policy() -> ProtectionPolicy:
    """Return the canonical default protection policy section."""
    return load_default_policy().protection


def destructive_policy() -> DestructivePolicy:
    """Return the canonical destructive-action and lab-original protection rules."""
    return load_default_policy().protection.destructive


def online_only_policy() -> OnlineOnlyPolicy:
    """Return the canonical online-only cloud-placeholder refusal rules."""
    return load_default_policy().protection.online_only


def filesystem_protection_policy() -> FilesystemProtectionPolicy:
    """Return the canonical filesystem containment rules (UNC/symlink refusal)."""
    return load_default_policy().protection.filesystem


def y_dna_sex_gate_policy() -> YDnaSexGatePolicy:
    """Return the canonical Y-DNA sex-gate rules (block_unless_forced vs warn_only)."""
    return load_default_policy().protection.y_dna_sex_gate


def is_deletable_origin(origin: str | None) -> bool:
    """Whether a library file's origin is eligible for confirmed output removal."""
    return origin == destructive_policy().deletable_origin


def lab_file_protected_code() -> str:
    """Return the canonical error code refusing deletion of lab/original files."""
    return destructive_policy().lab_file_protected_code


def lab_file_protected_text(
    *,
    locale: str | None = "en",
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> str:
    """Resolve the localized lab-original protection notice."""
    resolved = resolve_protection_policy(
        region="default",
        locale=locale,
        os_locale=os_locale,
        policy_root=policy_root,
    )
    return resolved.resolved_texts[
        resolved.protection.destructive.lab_file_protected_text_key
    ]


def destructive_disabled_code() -> str:
    """Return the canonical error code refusing destructive actions when disabled."""
    return destructive_policy().destructive_disabled_code


def conversion_required_code() -> str:
    """Return the canonical error code refusing source removal without conversion evidence."""
    return destructive_policy().conversion_required_code


def conversion_required_status() -> str:
    """Return the required lossless verification status before source removal."""
    return destructive_policy().conversion_required_status


def is_y_lineage_command(command: str) -> bool:
    """Whether ``command`` uses block-unless-forced Y-DNA sex gating."""
    return command.strip() in y_dna_sex_gate_policy().block_unless_forced_commands


def is_y_lineage_operation(op: str) -> bool:
    """Whether API operation ``op`` uses block-unless-forced Y-DNA sex gating."""
    return op.strip() in y_dna_sex_gate_policy().block_unless_forced_operations


def is_y_sex_blocking_confidence(confidence: str, *, declared: bool = False) -> bool:
    """Whether sex evidence with ``(confidence, declared)`` is strong enough to gate."""
    blocking = y_dna_sex_gate_policy().blocking_confidences
    return (declared and "declared" in blocking) or confidence.strip() in blocking


def y_dna_gate_mode_for_command(
    command: str, *, target: str | None = None
) -> YDnaSexGateMode:
    """Classify a CLI command into its owner-approved Y-DNA sex-gate mode.

    Owner-approved call #7 preserves the intentional asymmetry:
    ``lineage y`` / ``y-str`` / ``y-private`` use ``block_unless_forced``, while
    ``extract`` for ``y`` / ``ymt`` targets uses ``warn_only``.
    """
    gate = y_dna_sex_gate_policy()
    normalized = command.strip()
    if normalized in gate.block_unless_forced_commands:
        return "block_unless_forced"
    if normalized in gate.warn_only_commands:
        if target is None or target.strip().casefold() in gate.warn_only_targets:
            return "warn_only"
    return "none"


def cohort_disclosure_policy(
    *,
    region: str | None = None,
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> CohortDisclosurePolicy:
    """Return the resolved cohort disclosure policy including any regional floor."""
    resolved = resolve_protection_policy(
        region=region, locale="en", os_locale=os_locale, policy_root=policy_root
    )
    return resolved.protection.cohort_disclosure


def cohort_disclosure_floor(
    *,
    region: str | None = None,
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> CohortDisclosureFloor | None:
    """Return the active region's optional stricter cohort disclosure floor."""
    resolved = resolve_protection_policy(
        region=region, locale="en", os_locale=os_locale, policy_root=policy_root
    )
    return resolved.region.cohort_disclosure_floor


def effective_cohort_minimums(
    *,
    min_samples: int | None = None,
    min_allele_count: int | None = None,
    min_carriers: int | None = None,
    min_relatedness: float | None = None,
    region: str | None = None,
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> EffectiveCohortMinimums:
    """Resolve effective cohort disclosure thresholds with optional regional floors.

    Owner-approved call #8 keeps ``21 / 10 / 10 / 0.09`` as global defaults while
    supporting stricter regional floors from ``policy/regions/*.json``. When the
    active region sets a non-null ``cohort_disclosure_floor`` field, explicit
    settings or CLI flags cannot lower that threshold below the regional floor.
    """
    resolved = resolve_protection_policy(
        region=region, locale="en", os_locale=os_locale, policy_root=policy_root
    )
    defaults = resolved.protection.cohort_disclosure
    floor = resolved.region.cohort_disclosure_floor

    samples = defaults.min_samples if min_samples is None else min_samples
    allele_count = (
        defaults.min_allele_count if min_allele_count is None else min_allele_count
    )
    carriers = defaults.min_carriers if min_carriers is None else min_carriers
    relatedness = (
        defaults.min_relatedness if min_relatedness is None else min_relatedness
    )

    if floor is not None:
        if floor.min_samples is not None:
            samples = max(samples, floor.min_samples)
        if floor.min_allele_count is not None:
            allele_count = max(allele_count, floor.min_allele_count)
        if floor.min_carriers is not None:
            carriers = max(carriers, floor.min_carriers)
        if floor.min_relatedness is not None:
            relatedness = max(relatedness, floor.min_relatedness)

    return EffectiveCohortMinimums(
        min_samples=samples,
        min_allele_count=allele_count,
        min_carriers=carriers,
        min_relatedness=relatedness,
    )


def beacon_sensitive_warning(
    *,
    region: str | None = None,
    locale: str | None = "en",
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> str:
    """Resolve the localized Beacon aggregate sensitivity warning."""
    resolved = resolve_protection_policy(
        region=region, locale=locale, os_locale=os_locale, policy_root=policy_root
    )
    return resolved.resolved_texts[
        resolved.protection.cohort_disclosure.beacon_warning_key
    ]
