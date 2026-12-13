"""Central tool licence gates, PGS rules, and resource rights helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache
from types import MappingProxyType

from .loader import load_default_policy, load_policy, normalize_policy_locale
from .models import (
    CyriusLicensePolicy,
    DoradoLicensePolicy,
    GeneIobioLicensePolicy,
    LicensesPolicy,
    ParaphaseLicensePolicy,
    PgsCatalogPolicy,
    PolicyLocaleCode,
    ResolvedPolicy,
    ResourceLicenseEntry,
    ToolLicensesPolicy,
)

# Maps GUI/CLI dataset aliases to their canonical resource_licenses key in licenses.json.
_RESOURCE_LICENSE_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "gene-map": "gene_map",
        "microarray-targets": "microarray",
        "mitotree-rcrs": "mitotree_rcrs",
        "ucsc-liftover-chains": "ucsc_liftover_chains",
        "yleaf-ybrowse-positions": "yleaf_ybrowse_positions",
        "yleaf-yfull-tree": "yleaf_yfull_tree",
    }
)


@lru_cache(maxsize=8)
def _cached_locale_policy(locale: PolicyLocaleCode) -> ResolvedPolicy:
    return load_policy(region="default", locale=locale, os_locale="en")


def licenses_policy() -> LicensesPolicy:
    """Return the canonical licenses policy section."""
    return load_default_policy().licenses


def tool_licenses_policy() -> ToolLicensesPolicy:
    """Return the canonical managed/external tool licence rules."""
    return load_default_policy().licenses.tool_licenses


def dorado_license_policy() -> DoradoLicensePolicy:
    """Return Dorado's ONT Public License acceptance gate metadata."""
    return load_default_policy().licenses.tool_licenses.dorado


def paraphase_license_policy() -> ParaphaseLicensePolicy:
    """Return Paraphase's dual BSD / PacBio licence constraints."""
    return load_default_policy().licenses.tool_licenses.paraphase


def cyrius_license_policy() -> CyriusLicensePolicy:
    """Return Cyrius's PolyForm Strict non-bundling constraint."""
    return load_default_policy().licenses.tool_licenses.cyrius


def gene_iobio_license_policy() -> GeneIobioLicensePolicy:
    """Return Frameshift Genomics terms for the optional gene.iobio hand-off."""
    return load_default_policy().licenses.tool_licenses.gene_iobio


def pgs_catalog_policy() -> PgsCatalogPolicy:
    """Return PGS Catalog author-licence rules and curated non-NC score map."""
    return load_default_policy().licenses.pgs_catalog


@lru_cache(maxsize=1)
def pgs_attribution_license_pattern() -> re.Pattern[str]:
    """Compiled regex matching CC-BY-4.0-only author licence strings."""
    return re.compile(pgs_catalog_policy().attribution_license_regex)


def is_pgs_author_license(license_text: str | None) -> bool:
    """Whether a PGS Catalog score's licence imposes author terms beyond attribution."""
    text = " ".join(str(license_text or "").split())
    if not text:
        return False
    catalog = pgs_catalog_policy()
    if text.startswith(catalog.default_license):
        return False
    return (
        pgs_attribution_license_pattern().fullmatch(text.casefold().rstrip(".")) is None
    )


def canonical_resource_license_id(resource_id: str) -> str:
    """Resolve a GUI/CLI dataset identifier to its canonical ``licenses.json`` key."""
    key = resource_id.strip()
    return _RESOURCE_LICENSE_ALIASES.get(key, key)


def resource_license(resource_id: str) -> ResourceLicenseEntry:
    """Return audited rights metadata for ``resource_id`` from ``licenses.json``."""
    canonical = canonical_resource_license_id(resource_id)
    entries = load_default_policy().licenses.resource_licenses
    if canonical not in entries:
        raise KeyError(f"Unknown resource license {resource_id!r}")
    return entries[canonical]


def resource_license_summary(
    resource_id: str,
    *,
    locale: str | None = "en",
    os_locale: str | None = None,
) -> str:
    """Resolve the audited licence summary for ``resource_id`` in ``locale``."""
    canonical = canonical_resource_license_id(resource_id)
    entry = resource_license(canonical)
    resolved_locale = normalize_policy_locale(os_locale if locale is None else locale)
    resolved = _cached_locale_policy(resolved_locale)
    locale_key = f"licenses.resource.{canonical}.summary"
    return resolved.resolved_texts.get(locale_key, entry.summary)


def readiness_terms_notice(
    *,
    locale: str | None = "en",
    os_locale: str | None = None,
) -> str:
    """Resolve the localized readiness terms-redistribution notice."""
    resolved_locale = normalize_policy_locale(os_locale if locale is None else locale)
    resolved = _cached_locale_policy(resolved_locale)
    key = resolved.licenses.readiness_terms_notice_key
    return resolved.resolved_texts[key]
