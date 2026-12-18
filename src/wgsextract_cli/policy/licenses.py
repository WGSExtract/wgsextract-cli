"""Central tool licence gates, PGS rules, and resource rights helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from .loader import load_default_policy, load_policy, normalize_policy_locale
from .models import (
    CommercialStatus,
    CyriusLicensePolicy,
    DoradoLicensePolicy,
    GeneIobioLicensePolicy,
    LicensesPolicy,
    LicenseStatus,
    ParaphaseLicensePolicy,
    PgsCatalogPolicy,
    PgsRestrictedScoreEntry,
    PolicyLocaleCode,
    ResolvedPolicy,
    ResourceLicenseEntry,
    ToolLicensesPolicy,
    UseDecision,
    UseType,
    UseTypesPolicy,
)

# Maps GUI/CLI dataset aliases to their canonical resource_licenses key in licenses.json.
_RESOURCE_LICENSE_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "ancestry-ref": "ancestry",
        "benchmark-ont-hg002": "benchmark_ont_hg002",
        "clair3-models-rerio": "clair3_models_rerio",
        "gene-map": "gene_map",
        "gerp-hg19": "gerp_hg19",
        "gerp-hg38": "gerp_hg38",
        "gnomad-v2.1.1": "gnomad_v2",
        "gnomad-v4.1": "gnomad_v4",
        "haplogrep:mitotree-rcrs": "mitotree_rcrs",
        "microarray-targets": "microarray",
        "mitotree-rcrs": "mitotree_rcrs",
        "ucsc-liftover-chains": "ucsc_liftover_chains",
        "yleaf-theytree": "yleaf_theytree",
        "yleaf-ybrowse-positions": "yleaf_ybrowse_positions",
        "yleaf-yfull-tree": "yleaf_yfull_tree",
        "yleaf:theytree": "yleaf_theytree",
        "yleaf:yfull-positions": "yleaf_ybrowse_positions",
        "yleaf:yfull-tree": "yleaf_yfull_tree",
    }
)

# URL fragment identifying ONT Rerio-derived Clair3 PyTorch checkpoints.
_CLAIR3_RERIO_URL_MARKER = "/clair3_models_rerio_pytorch/"

# Maps tool/feature aliases to their canonical tool_licenses key in licenses.json.
_TOOL_LICENSE_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "cyrius": "cyrius",
        "tool:cyrius": "cyrius",
        "health cyp2d6": "cyrius",
        "dorado": "dorado",
        "tool:dorado": "dorado",
        "reads basecall": "dorado",
        "gene_iobio": "gene_iobio",
        "gene-iobio": "gene_iobio",
        "web:gene-iobio": "gene_iobio",
        "paraphase": "paraphase",
        "tool:paraphase": "paraphase",
    }
)


@dataclass(frozen=True)
class UseRestriction:
    """Resolved use-type rule for a registered resource, tool, or score."""

    id: str
    allowed_use: tuple[UseType, ...]
    summary: str
    license_url: str
    use_status: LicenseStatus = "verified"
    commercial_status: CommercialStatus = "allowed"

    def decision_for(self, active: UseType) -> UseDecision:
        if self.use_status == "verified":
            return "allowed" if active in self.allowed_use else "disallowed"
        if active == "commercial" and self.commercial_status == "restricted":
            return "disallowed"
        return "unverified"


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


@lru_cache(maxsize=1)
def pgs_noncommercial_license_pattern() -> re.Pattern[str]:
    """Compiled regex matching unambiguous non-commercial PGS author licence clauses."""
    return re.compile(pgs_catalog_policy().noncommercial_license_regex)


@lru_cache(maxsize=1)
def pgs_noncommercial_negation_pattern() -> re.Pattern[str]:
    """Compiled regex identifying negated commercial permission clauses (e.g. 'requires no ...')."""
    return re.compile(pgs_catalog_policy().noncommercial_negation_regex)


@lru_cache(maxsize=1)
def pgs_academic_only_license_pattern() -> re.Pattern[str]:
    """Compiled regex matching unambiguous academic-only PGS author licence clauses."""
    return re.compile(pgs_catalog_policy().academic_only_license_regex)


def pgs_license_text_allowed_use(
    license_text: str | None,
) -> tuple[UseType, ...] | None:
    """Infer an explicit ``allowed_use`` restriction from unambiguous PGS licence text.

    Checks explicit academic-only and non-commercial restriction clauses before
    exempting PGS Catalog boilerplate, while ignoring negated clauses such as
    'commercial use requires no additional permission'.
    """
    text = " ".join(str(license_text or "").split())
    if not text:
        return None
    normalized = text.casefold().rstrip(".")
    if pgs_attribution_license_pattern().fullmatch(normalized) is not None:
        return None
    if pgs_academic_only_license_pattern().search(normalized) is not None:
        return ("academic",)
    negation = pgs_noncommercial_negation_pattern()
    for match in pgs_noncommercial_license_pattern().finditer(normalized):
        if negation.search(match.group(0)) is None:
            return ("personal", "academic")
    if text.startswith(pgs_catalog_policy().default_license):
        return None
    return None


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


def use_types_policy() -> UseTypesPolicy:
    """Return the canonical self-certified use_type defaults and choices."""
    return load_default_policy().licenses.use_types


def normalize_use_type(value: str | None = None) -> UseType:
    """Validate and normalize a use_type string; None reads config.toml (default: personal)."""
    if value is None:
        return configured_use_type()
    if not isinstance(value, str):
        raise ValueError(f"Invalid use_type {value!r}")
    policy = use_types_policy()
    cleaned = value.strip().lower()
    if not cleaned:
        return policy.default_use_type
    for candidate in policy.ordered_use_types:
        if candidate == cleaned:
            return candidate
    expected = ", ".join(policy.ordered_use_types)
    raise ValueError(f"Invalid use_type {value!r}; choose one of: {expected}.")


def configured_use_type() -> UseType:
    """Read ``use_type`` from config.toml (unset counts as ``personal``)."""
    from wgsextract_cli.core.config import ensure_settings_loaded, settings

    ensure_settings_loaded()
    raw = settings.get("use_type")
    if raw is None:
        return use_types_policy().default_use_type
    return normalize_use_type(str(raw))


def pgs_restricted_score(pgs_id: str) -> PgsRestrictedScoreEntry | None:
    """Return the central use-type restriction for ``pgs_id``, or None if unrestricted."""
    key = pgs_id.strip().removeprefix("pgs-score:")
    return pgs_catalog_policy().restricted_scores.get(key)


def _tool_restriction(tool_key: str) -> UseRestriction:
    tools = tool_licenses_policy()
    if tool_key == "cyrius":
        c = tools.cyrius
        return UseRestriction(
            "cyrius",
            c.allowed_use,
            c.note,
            c.license_url,
            use_status="verified",
            commercial_status="allowed"
            if "commercial" in c.allowed_use
            else "restricted",
        )
    if tool_key == "dorado":
        d = tools.dorado
        return UseRestriction(
            "dorado",
            d.allowed_use,
            f"{d.name}: {d.terms}.",
            d.url,
            use_status="verified",
            commercial_status="allowed"
            if "commercial" in d.allowed_use
            else "restricted",
        )
    if tool_key == "gene_iobio":
        g = tools.gene_iobio
        return UseRestriction(
            "gene_iobio",
            g.allowed_use,
            g.license_summary,
            g.license_url,
            use_status="verified",
            commercial_status="allowed"
            if "commercial" in g.allowed_use
            else "restricted",
        )
    if tool_key == "paraphase":
        p = tools.paraphase
        return UseRestriction(
            "paraphase",
            p.allowed_use,
            f"Paraphase v{p.pinned_bsd_version} ({p.bsd_license}).",
            p.license_url,
            use_status="verified",
            commercial_status="allowed"
            if "commercial" in p.allowed_use
            else "restricted",
        )
    raise KeyError(f"Unknown tool license {tool_key!r}")


def use_restriction(resource_or_feature_id: str) -> UseRestriction | None:
    """Resolve ``resource_or_feature_id`` across resource, tool, and PGS licence catalogs."""
    raw = resource_or_feature_id.strip()
    if not raw:
        return None
    canonical = canonical_resource_license_id(raw)
    resources = licenses_policy().resource_licenses
    if canonical in resources:
        entry = resources[canonical]
        return UseRestriction(
            id=canonical,
            allowed_use=entry.allowed_use,
            summary=entry.summary,
            license_url=entry.license_url,
            use_status=entry.use_status,
            commercial_status=entry.commercial_status,
        )
    tool_key = _TOOL_LICENSE_ALIASES.get(raw) or _TOOL_LICENSE_ALIASES.get(raw.lower())
    if tool_key is not None:
        return _tool_restriction(tool_key)
    pgs_key = raw.removeprefix("pgs-score:")
    if score := pgs_catalog_policy().restricted_scores.get(pgs_key):
        return UseRestriction(
            id=pgs_key,
            allowed_use=score.allowed_use,
            summary=score.summary,
            license_url=score.license_url,
            use_status="verified",
            commercial_status="allowed"
            if "commercial" in score.allowed_use
            else "restricted",
        )
    return None


def allowed_use_for(resource_or_feature_id: str) -> tuple[UseType, ...] | None:
    """Return the verified allowed use_type set, or None when use_status is unverified."""
    restriction = use_restriction(resource_or_feature_id)
    if restriction is None:
        raise KeyError(
            f"Unknown resource or feature license {resource_or_feature_id!r}"
        )
    if restriction.use_status != "verified":
        return None
    return restriction.allowed_use


def use_policy_decision(
    resource_or_feature_id: str,
    *,
    use_type: str | None = None,
) -> UseDecision:
    """Return the tri-state policy decision ('allowed', 'disallowed', or 'unverified')."""
    restriction = use_restriction(resource_or_feature_id)
    if restriction is None:
        raise KeyError(
            f"Unknown resource or feature license {resource_or_feature_id!r}"
        )
    active = normalize_use_type(use_type)
    return restriction.decision_for(active)


def is_use_allowed(
    resource_or_feature_id: str,
    *,
    use_type: str | None = None,
) -> bool:
    """Return True ONLY when ``use_type`` has a verified grant in central policy.

    Unverified entries return False so callers never receive a false-affirmative
    grant; use ``use_policy_decision`` to distinguish ``unverified`` from
    ``disallowed``.
    """
    return use_policy_decision(resource_or_feature_id, use_type=use_type) == "allowed"


def format_use_type_refusal(
    restriction: UseRestriction,
    active_use_type: UseType,
    *,
    label: str | None = None,
) -> str:
    """Format a clear refusal message naming the licence summary and terms URL."""
    name = label or restriction.id
    terms_part = f" Terms: {restriction.license_url}" if restriction.license_url else ""
    if restriction.allowed_use:
        allowed_part = f" (allowed: {', '.join(restriction.allowed_use)})"
    else:
        allowed_part = " (commercial use restricted; conversion terms unverified)"
    return (
        f"{name} is not available for use_type={active_use_type!r}"
        f"{allowed_part}. Licence: {restriction.summary}{terms_part}"
    )


def require_allowed_use(
    resource_or_feature_id: str,
    *,
    use_type: str | None = None,
    label: str | None = None,
) -> None:
    """Refuse ``resource_or_feature_id`` when ``use_type`` is disallowed by central policy.

    Raises ``KeyError`` if ``resource_or_feature_id`` is not registered in the
    central licence policy, and ``UsageError`` (naming the licence summary and
    terms URL) when the active use type is disallowed. Unverified entries without
    a verified commercial restriction are not blocked.
    """
    restriction = use_restriction(resource_or_feature_id)
    if restriction is None:
        raise KeyError(
            f"Unknown resource or feature license {resource_or_feature_id!r}"
        )
    active = normalize_use_type(use_type)
    if restriction.decision_for(active) == "disallowed":
        from wgsextract_cli.core.utils import UsageError

        raise UsageError(format_use_type_refusal(restriction, active, label=label))


def require_allowed_use_if_listed(
    resource_or_feature_id: str,
    *,
    use_type: str | None = None,
    label: str | None = None,
) -> None:
    """Enforce central policy when ``resource_or_feature_id`` is in the catalog."""
    restriction = use_restriction(resource_or_feature_id)
    if restriction is None:
        return
    active = normalize_use_type(use_type)
    if restriction.decision_for(active) == "disallowed":
        from wgsextract_cli.core.utils import UsageError

        raise UsageError(format_use_type_refusal(restriction, active, label=label))


def require_allowed_tool(
    tool_name: str,
    *,
    use_type: str | None = None,
) -> None:
    """Enforce central tool-licence ``allowed_use`` rules for an optional tool."""
    tool_key = _TOOL_LICENSE_ALIASES.get(tool_name.strip().lower())
    if tool_key is not None:
        require_allowed_use(tool_key, use_type=use_type, label=tool_name)


def require_allowed_haplogrep_tree(
    tree_id: str,
    *,
    use_type: str | None = None,
) -> None:
    """Enforce central licence ``allowed_use`` rules for a Haplogrep tree ID."""
    require_allowed_use_if_listed(tree_id, use_type=use_type, label=tree_id)


def require_allowed_pgs_score(
    pgs_id: str,
    *,
    use_type: str | None = None,
) -> None:
    """Enforce central licence ``allowed_use`` rules for a PGS Catalog score ID."""
    if pgs_restricted_score(pgs_id) is not None:
        require_allowed_use(pgs_id, use_type=use_type, label=pgs_id)


def require_allowed_pgs_license_text(
    license_text: str | None,
    *,
    score_id: str | None = None,
    license_url: str | None = None,
    use_type: str | None = None,
) -> None:
    """Enforce unambiguous non-commercial or academic-only clauses in PGS licence text."""
    allowed = pgs_license_text_allowed_use(license_text)
    if allowed is None:
        return
    active = normalize_use_type(use_type)
    if active in allowed:
        return
    from wgsextract_cli.core.utils import UsageError

    catalog = pgs_catalog_policy()
    cleaned_text = " ".join(str(license_text or "").split())
    target_id = score_id or "PGS scoring file"
    url = license_url or (
        f"{catalog.catalog_origin}/score/{score_id}/"
        if score_id and re.fullmatch(r"PGS[0-9]{6}", score_id)
        else catalog.catalog_origin
    )
    restriction = UseRestriction(
        id=target_id,
        allowed_use=allowed,
        summary=cleaned_text,
        license_url=url,
        use_status="verified",
        commercial_status="restricted",
    )
    raise UsageError(format_use_type_refusal(restriction, active, label=target_id))


def is_rerio_clair3_source_url(source_url: str | None) -> bool:
    """Return True when a pinned Clair3 checkpoint URL comes from ONT Rerio."""
    return bool(source_url and _CLAIR3_RERIO_URL_MARKER in source_url)


def require_allowed_clair3_model(
    model_name: str,
    *,
    source_url: str | None = None,
    use_type: str | None = None,
) -> None:
    """Enforce central commercial restrictions on Rerio-derived Clair3 checkpoints."""
    if is_rerio_clair3_source_url(source_url):
        require_allowed_use(
            "clair3_models_rerio",
            use_type=use_type,
            label=f"Clair3 Rerio model {model_name}",
        )
