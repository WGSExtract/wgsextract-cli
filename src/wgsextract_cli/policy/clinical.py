"""Central clinical disclaimer, health-gate, and offline (region, locale) helpers."""

from __future__ import annotations

from functools import lru_cache

from .loader import (
    detect_policy_region,
    load_default_policy,
    load_policy,
    normalize_policy_locale,
)
from .models import (
    DisclaimerRule,
    HealthGatePolicy,
    PolicyLocaleCode,
    PolicyRegionCode,
    ResolvedPolicy,
)


def configured_policy_region() -> str | None:
    """Read optional ``policy_region`` override from config.toml strictly offline."""
    from wgsextract_cli.core.config import settings

    raw = settings.get("policy_region")
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped:
            return stripped
    return None


@lru_cache(maxsize=32)
def _cached_resolved_policy(
    region: PolicyRegionCode, locale: PolicyLocaleCode
) -> ResolvedPolicy:
    return load_policy(region=region, locale=locale, os_locale="en")


def resolve_clinical_policy(
    *,
    region: str | None = None,
    locale: str | None = "en",
    os_locale: str | None = None,
) -> ResolvedPolicy:
    """Resolve the active clinical policy offline from config.toml and OS locale.

    Resolution cascade: explicit ``region`` -> ``config.toml`` ``policy_region`` ->
    offline OS locale tag (never GeoIP). Defaults ``locale`` to ``"en"`` for CLI
    outputs unless callers request ``locale=None`` (OS locale) or a specific tag.
    """
    region_override = configured_policy_region() if region is None else region
    resolved_region = detect_policy_region(os_locale, policy_region=region_override)
    resolved_locale = normalize_policy_locale(os_locale if locale is None else locale)
    return _cached_resolved_policy(resolved_region, resolved_locale)


def default_clinical_disclaimer(disclaimer_id: str) -> str:
    """Return the canonical region-neutral English disclaimer for ``disclaimer_id``."""
    disclaimers = load_default_policy().resolved_disclaimers
    if disclaimer_id not in disclaimers:
        raise KeyError(f"Unknown clinical disclaimer {disclaimer_id!r}")
    return disclaimers[disclaimer_id]


def clinical_disclaimer(
    disclaimer_id: str,
    *,
    region: str | None = None,
    locale: str | None = "en",
    os_locale: str | None = None,
) -> str:
    """Resolve a clinical disclaimer through the offline ``(region, locale)`` cascade."""
    resolved = resolve_clinical_policy(
        region=region, locale=locale, os_locale=os_locale
    )
    if disclaimer_id not in resolved.resolved_disclaimers:
        raise KeyError(f"Unknown clinical disclaimer {disclaimer_id!r}")
    return resolved.resolved_disclaimers[disclaimer_id]


def disclaimer_rule(disclaimer_id: str) -> DisclaimerRule:
    """Return the canonical disclaimer rule metadata for ``disclaimer_id``."""
    rules = load_default_policy().clinical.disclaimers
    if disclaimer_id not in rules:
        raise KeyError(f"Unknown clinical disclaimer {disclaimer_id!r}")
    return rules[disclaimer_id]


def health_gate_policy() -> HealthGatePolicy:
    """Return the canonical GUI HealthGate policy metadata."""
    return load_default_policy().clinical.health_gate


def is_health_gated_task(task_id: str) -> bool:
    """Whether ``task_id`` requires HealthGate acknowledgement."""
    return task_id in load_default_policy().clinical.health_gate.gated_tasks
