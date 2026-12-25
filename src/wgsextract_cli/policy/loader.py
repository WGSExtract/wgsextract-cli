"""Deterministic offline loader and cascade resolver for policy/."""

from __future__ import annotations

import hashlib
import json
import locale as _locale
import math
import os
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from functools import lru_cache
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import cast

from .models import (
    ArtifactsLimitsPolicy,
    AuthLimitsPolicy,
    ClinicalPolicy,
    CohortDisclosureFloor,
    CohortDisclosurePolicy,
    CommercialStatus,
    ConsentVersions,
    CspLimitsPolicy,
    CyriusLicensePolicy,
    DesktopConsentState,
    DestructivePolicy,
    DisclaimerRule,
    DocsLinksPolicy,
    DoradoLicensePolicy,
    ExternalToolsPolicy,
    FilesystemProtectionPolicy,
    GeneIobioLicensePolicy,
    HealthGatePolicy,
    HttpLimitsPolicy,
    JobsLimitsPolicy,
    LibraryLimitsPolicy,
    LicensesPolicy,
    LicenseStatus,
    LimitsPolicy,
    LineageLinksPolicy,
    LineageLinkTemplate,
    LocaleBundle,
    McpLimitsPolicy,
    NetworkLinksPolicy,
    NetworkMode,
    NetworkModesPolicy,
    OnlineOnlyPolicy,
    ParaphaseLicensePolicy,
    PersonPhotoLimitsPolicy,
    PgsCatalogPolicy,
    PgsRestrictedScoreEntry,
    PolicyLocaleCode,
    PolicyRegionCode,
    PrivacyRedactionPolicy,
    ProblemReportPolicy,
    ProtectionPolicy,
    QualityThresholdsPolicy,
    QueriesLimitsPolicy,
    RegionOverlay,
    RemoteSessionPolicy,
    ResolvedPolicy,
    ResourceLicenseEntry,
    StorageLimitsPolicy,
    ToolLicensesPolicy,
    TransportPolicy,
    UseType,
    UseTypesPolicy,
    ViewerLimitsPolicy,
    YDnaSexGatePolicy,
)
from .schema import load_strict_json_object, validate_policy_document

SUPPORTED_REGIONS: tuple[PolicyRegionCode, ...] = ("default", "US", "EU", "GB")
SUPPORTED_LOCALES: tuple[PolicyLocaleCode, ...] = ("en", "de", "fr", "pt-BR")

EU_COUNTRY_CODES: frozenset[str] = frozenset(
    {
        "AT",
        "BE",
        "BG",
        "CY",
        "CZ",
        "DE",
        "DK",
        "EE",
        "ES",
        "FI",
        "FR",
        "GR",
        "HR",
        "HU",
        "IE",
        "IT",
        "LT",
        "LU",
        "LV",
        "MT",
        "NL",
        "PL",
        "PT",
        "RO",
        "SE",
        "SI",
        "SK",
    }
)

_LOCALE_EXACT: Mapping[str, PolicyLocaleCode] = MappingProxyType(
    {
        "en": "en",
        "de": "de",
        "fr": "fr",
        "pt-br": "pt-BR",
    }
)

_LOCALE_PRIMARY: Mapping[str, PolicyLocaleCode] = MappingProxyType(
    {
        "en": "en",
        "de": "de",
        "fr": "fr",
        "pt": "pt-BR",
    }
)

_NETWORK_MODES: frozenset[str] = frozenset({"off", "low", "full"})
_DESKTOP_CONSENTS: frozenset[str] = frozenset({"pending", "accepted", "deferred"})
_USE_TYPES: frozenset[str] = frozenset({"personal", "academic", "commercial"})
_LICENSE_STATUSES: frozenset[str] = frozenset({"verified", "unverified"})
_COMMERCIAL_STATUSES: frozenset[str] = frozenset(
    {"allowed", "restricted", "unverified"}
)

# Validates well-formed BCP-47 / POSIX locale tags before stripping encoding (.)
# or modifier (@) suffixes so path syntax like "../../etc/passwd" is rejected fail-closed.
_VALID_LOCALE_TAG_RE = re.compile(
    r"^(?:[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})*|[Cc]|[Pp][Oo][Ss][Ii][Xx])"
    r"(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)?"
    r"(?:@[A-Za-z0-9][A-Za-z0-9_-]*)?$"
)


def _validate_locale_tag(tag: str) -> str:
    trimmed = tag.strip()
    if not trimmed:
        return ""
    if (
        "/" in trimmed
        or "\\" in trimmed
        or "\x00" in trimmed
        or ".." in trimmed
        or _VALID_LOCALE_TAG_RE.fullmatch(trimmed) is None
    ):
        raise ValueError(f"Malformed locale tag {tag!r}")
    return trimmed


def system_locale_tag() -> str:
    """Read the offline OS locale tag using consistent POSIX env priority.

    Checks LC_ALL, LC_MESSAGES, LANG (matching Go and Node TS), then falls back
    to the active Python locale. Unrecognized non-BCP-47 implicit host values
    degrade safely to "" (default/en); never uses network or GeoIP.
    """
    for raw in (
        os.environ.get("LC_ALL"),
        os.environ.get("LC_MESSAGES"),
        os.environ.get("LANG"),
    ):
        if raw and raw.strip():
            try:
                return _validate_locale_tag(raw)
            except ValueError:
                return ""
    active = _locale.getlocale()[0]
    if active and active.strip():
        try:
            return _validate_locale_tag(active)
        except ValueError:
            return ""
    return ""


def _strip_locale_modifiers(valid_tag: str) -> str:
    clean = valid_tag
    if "@" in clean:
        clean = clean.split("@", 1)[0]
    if "." in clean:
        clean = clean.split(".", 1)[0]
    return clean.replace("_", "-").strip("-")


def _extract_region_subtag(valid_tag: str) -> str:
    clean = _strip_locale_modifiers(valid_tag)
    if not clean or clean.upper() in {"C", "POSIX"}:
        return ""
    parts = [part for part in clean.split("-") if part]
    if len(parts) < 2:
        return ""
    idx = 1
    if len(parts[idx]) == 4 and parts[idx].isascii() and parts[idx].isalpha():
        idx += 1
    if (
        idx < len(parts)
        and len(parts[idx]) == 2
        and parts[idx].isascii()
        and parts[idx].isalpha()
    ):
        return parts[idx].upper()
    return ""


def _map_country_to_region(country_code: str) -> PolicyRegionCode:
    code = country_code.strip().upper()
    if code == "US":
        return "US"
    if code in {"GB", "UK"}:
        return "GB"
    if code == "EU" or code in EU_COUNTRY_CODES:
        return "EU"
    return "default"


def detect_policy_region(
    locale_tag: str | None = None,
    *,
    policy_region: str | None = None,
) -> PolicyRegionCode:
    """Resolve the policy region strictly offline from override or OS locale tag.

    Never uses network calls or GeoIP. Rejects malformed locale tags and
    unsupported policy_region overrides fail-closed.
    """
    valid_locale = (
        system_locale_tag() if locale_tag is None else _validate_locale_tag(locale_tag)
    )
    if policy_region is not None and policy_region.strip():
        raw = policy_region.strip()
        upper = raw.upper()
        if upper == "DEFAULT":
            return "default"
        if upper == "US":
            return "US"
        if upper in {"GB", "UK"}:
            return "GB"
        if upper == "EU" or upper in EU_COUNTRY_CODES:
            return "EU"
        raise ValueError(
            f"Unsupported policy_region override {raw!r}; expected one of "
            f"{', '.join(SUPPORTED_REGIONS)} or an ISO-3166 EU member state code."
        )
    country = _extract_region_subtag(valid_locale)
    return _map_country_to_region(country) if country else "default"


def normalize_policy_locale(locale_tag: str | None = None) -> PolicyLocaleCode:
    """Validate and normalize a BCP-47 / POSIX locale tag to a supported policy locale.

    Malformed tags and path syntax are rejected fail-closed; well-formed
    unsupported tags fall back to English.
    """
    valid_locale = (
        system_locale_tag() if locale_tag is None else _validate_locale_tag(locale_tag)
    )
    clean = _strip_locale_modifiers(valid_locale).lower()
    if not clean or clean in {"c", "posix"}:
        return "en"
    if exact := _LOCALE_EXACT.get(clean):
        return exact
    primary = clean.split("-", 1)[0]
    return _LOCALE_PRIMARY.get(primary, "en")


def _policy_resource_root() -> Path | resources.abc.Traversable:
    """Locate the canonical policy/ tree from package assets (including zipimport) or source checkout."""
    packaged = resources.files("wgsextract_cli").joinpath("assets", "policy")
    if packaged.joinpath("defaults", "clinical.json").is_file():
        return packaged
    repo_root = Path(__file__).resolve().parents[3] / "policy"
    if (repo_root / "defaults" / "clinical.json").is_file():
        return repo_root
    raise FileNotFoundError(
        "Canonical policy directory not found in package assets or repository root."
    )


def default_policy_root() -> Path:
    """Locate the canonical policy/ tree as a filesystem Path."""
    root = _policy_resource_root()
    if isinstance(root, Path):
        return root
    raise FileNotFoundError(
        "Canonical policy directory is not on a local filesystem path."
    )


def _bundled_schema_path() -> Path | resources.abc.Traversable:
    schema_path = _policy_resource_root().joinpath("schemas", "policy.1.schema.json")
    if not schema_path.is_file():
        raise FileNotFoundError(f"Bundled policy schema not found at {schema_path}")
    return schema_path


def _read_json_object(
    path: Path | resources.abc.Traversable,
    expected_kind: str,
) -> Mapping[str, object]:
    raw = load_strict_json_object(path)
    return validate_policy_document(
        raw,
        schema_path=_bundled_schema_path(),
        expected_kind=expected_kind,
        source_label=str(path),
    )


def _req_obj(obj: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = obj.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"Expected object for key {key!r}")
    return cast(Mapping[str, object], value)


def _req_str(obj: Mapping[str, object], key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Expected string for key {key!r}")
    return value


def _req_bool(obj: Mapping[str, object], key: str) -> bool:
    value = obj.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"Expected boolean for key {key!r}")
    return value


def _req_int(obj: Mapping[str, object], key: str) -> int:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer for key {key!r}")
    return value


def _req_float(obj: Mapping[str, object], key: str) -> float:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Expected number for key {key!r}")
    return float(value)


def _opt_int(obj: Mapping[str, object], key: str) -> int | None:
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer or null for key {key!r}")
    return value


def _opt_float(obj: Mapping[str, object], key: str) -> float | None:
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Expected number or null for key {key!r}")
    return float(value)


def _req_str_tuple(obj: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = obj.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Expected string array for key {key!r}")
    return tuple(cast(list[str], value))


def _req_str_map(obj: Mapping[str, object], key: str) -> Mapping[str, str]:
    raw = _req_obj(obj, key)
    result: dict[str, str] = {}
    for k, v in sorted(raw.items()):
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError(f"Expected string map for key {key!r}")
        result[k] = v
    return MappingProxyType(result)


def _req_network_mode(obj: Mapping[str, object], key: str) -> NetworkMode:
    value = _req_str(obj, key)
    if value not in _NETWORK_MODES:
        raise ValueError(f"Invalid network mode {value!r} for key {key!r}")
    return cast(NetworkMode, value)


def _req_desktop_consent(obj: Mapping[str, object], key: str) -> DesktopConsentState:
    value = _req_str(obj, key)
    if value not in _DESKTOP_CONSENTS:
        raise ValueError(f"Invalid desktop consent {value!r} for key {key!r}")
    return cast(DesktopConsentState, value)


def _req_use_type(obj: Mapping[str, object], key: str) -> UseType:
    value = _req_str(obj, key)
    if value not in _USE_TYPES:
        raise ValueError(f"Invalid use type {value!r} for key {key!r}")
    return cast(UseType, value)


def _req_allowed_use(
    obj: Mapping[str, object], key: str, *, allow_empty: bool = False
) -> tuple[UseType, ...]:
    values = _req_str_tuple(obj, key)
    if (not allow_empty and not values) or len(values) != len(set(values)):
        raise ValueError(f"Invalid allowed_use list for key {key!r}")
    for item in values:
        if item not in _USE_TYPES:
            raise ValueError(f"Invalid use type {item!r} in {key!r}")
    return cast(tuple[UseType, ...], values)


def _req_license_status(obj: Mapping[str, object], key: str) -> LicenseStatus:
    value = _req_str(obj, key)
    if value not in _LICENSE_STATUSES:
        raise ValueError(f"Invalid license status {value!r} for key {key!r}")
    return cast(LicenseStatus, value)


def _req_commercial_status(obj: Mapping[str, object], key: str) -> CommercialStatus:
    value = _req_str(obj, key)
    if value not in _COMMERCIAL_STATUSES:
        raise ValueError(f"Invalid commercial status {value!r} for key {key!r}")
    return cast(CommercialStatus, value)


def _parse_clinical(raw: Mapping[str, object]) -> ClinicalPolicy:
    cv = _req_obj(raw, "consent_versions")
    consent_versions = ConsentVersions(
        dorado_license=_req_int(cv, "dorado_license"),
        first_launch_network=_req_int(cv, "first_launch_network"),
        gene_iobio=_req_int(cv, "gene_iobio"),
        health_gate=_req_int(cv, "health_gate"),
        hirisplex_upload=_req_int(cv, "hirisplex_upload"),
        problem_report=_req_int(cv, "problem_report"),
        remote_viewer=_req_int(cv, "remote_viewer"),
    )
    raw_disclaimers = _req_obj(raw, "disclaimers")
    disclaimers: dict[str, DisclaimerRule] = {}
    for disc_id, disc_obj in sorted(raw_disclaimers.items()):
        if not isinstance(disc_obj, Mapping):
            raise ValueError(f"Disclaimer {disc_id!r} must be an object")
        d = cast(Mapping[str, object], disc_obj)
        disclaimers[disc_id] = DisclaimerRule(
            opt_in_api_field=_req_str(d, "opt_in_api_field"),
            opt_in_cli_flag=_req_str(d, "opt_in_cli_flag"),
            requires_opt_in=_req_bool(d, "requires_opt_in"),
            text_key=_req_str(d, "text_key"),
        )
    hg = _req_obj(raw, "health_gate")
    health_gate = HealthGatePolicy(
        acknowledge_text_key=_req_str(hg, "acknowledge_text_key"),
        body_text_key=_req_str(hg, "body_text_key"),
        consent_version=_req_int(hg, "consent_version"),
        gated_tasks=_req_str_tuple(hg, "gated_tasks"),
        once_text_key=_req_str(hg, "once_text_key"),
        storage_key=_req_str(hg, "storage_key"),
        title_text_key=_req_str(hg, "title_text_key"),
        ungated_advanced_tasks=_req_str_tuple(hg, "ungated_advanced_tasks"),
    )
    return ClinicalPolicy(
        consent_versions=consent_versions,
        disclaimers=MappingProxyType(disclaimers),
        health_gate=health_gate,
    )


def _parse_licenses(raw: Mapping[str, object]) -> LicensesPolicy:
    pgs = _req_obj(raw, "pgs_catalog")
    raw_restricted = _req_obj(pgs, "restricted_scores")
    restricted_scores: dict[str, PgsRestrictedScoreEntry] = {}
    for score_id, score_obj in sorted(raw_restricted.items()):
        if not isinstance(score_obj, Mapping):
            raise ValueError(f"Restricted PGS score {score_id!r} must be an object")
        s = cast(Mapping[str, object], score_obj)
        restricted_scores[score_id] = PgsRestrictedScoreEntry(
            allowed_use=_req_allowed_use(s, "allowed_use"),
            license_url=_req_str(s, "license_url"),
            summary=_req_str(s, "summary"),
        )
    pgs_catalog = PgsCatalogPolicy(
        academic_only_license_regex=_req_str(pgs, "academic_only_license_regex"),
        attribution_license_regex=_req_str(pgs, "attribution_license_regex"),
        catalog_origin=_req_str(pgs, "catalog_origin"),
        curated_scores=_req_str_map(pgs, "curated_scores"),
        default_license=_req_str(pgs, "default_license"),
        noncommercial_license_regex=_req_str(pgs, "noncommercial_license_regex"),
        noncommercial_negation_regex=_req_str(pgs, "noncommercial_negation_regex"),
        restricted_scores=MappingProxyType(restricted_scores),
        weights_root=_req_str(pgs, "weights_root"),
    )
    raw_resources = _req_obj(raw, "resource_licenses")
    resource_licenses: dict[str, ResourceLicenseEntry] = {}
    for res_id, res_obj in sorted(raw_resources.items()):
        if not isinstance(res_obj, Mapping):
            raise ValueError(f"Resource license {res_id!r} must be an object")
        r = cast(Mapping[str, object], res_obj)
        use_status = _req_license_status(r, "use_status")
        commercial_status = _req_commercial_status(r, "commercial_status")
        allowed_use = _req_allowed_use(
            r, "allowed_use", allow_empty=(use_status == "unverified")
        )
        if use_status == "unverified":
            if allowed_use:
                raise ValueError(
                    f"Unverified resource license {res_id!r} must not declare allowed_use"
                )
            if commercial_status == "allowed":
                raise ValueError(
                    f"Unverified resource license {res_id!r} cannot have commercial_status='allowed'"
                )
        else:
            expected_comm = "allowed" if "commercial" in allowed_use else "restricted"
            if commercial_status != expected_comm:
                raise ValueError(
                    f"Resource license {res_id!r} commercial_status={commercial_status!r} "
                    f"contradicts allowed_use={allowed_use!r}"
                )
        resource_licenses[res_id] = ResourceLicenseEntry(
            allowed_use=allowed_use,
            attribution=_req_str(r, "attribution"),
            commercial_status=commercial_status,
            license=_req_str(r, "license"),
            license_url=_req_str(r, "license_url"),
            redistributable=_req_bool(r, "redistributable"),
            restrictions=_req_str(r, "restrictions"),
            summary=_req_str(r, "summary"),
            use_status=use_status,
        )
    tools = _req_obj(raw, "tool_licenses")
    cy = _req_obj(tools, "cyrius")
    do = _req_obj(tools, "dorado")
    gi = _req_obj(tools, "gene_iobio")
    pa = _req_obj(tools, "paraphase")
    tool_licenses = ToolLicensesPolicy(
        cyrius=CyriusLicensePolicy(
            allowed_use=_req_allowed_use(cy, "allowed_use"),
            bundle_allowed=_req_bool(cy, "bundle_allowed"),
            license_name=_req_str(cy, "license_name"),
            license_url=_req_str(cy, "license_url"),
            noncommercial_only=_req_bool(cy, "noncommercial_only"),
            note=_req_str(cy, "note"),
            pinned_version=_req_str(cy, "pinned_version"),
        ),
        dorado=DoradoLicensePolicy(
            allowed_use=_req_allowed_use(do, "allowed_use"),
            consent_version=_req_int(do, "consent_version"),
            name=_req_str(do, "name"),
            requires_acceptance=_req_bool(do, "requires_acceptance"),
            terms=_req_str(do, "terms"),
            url=_req_str(do, "url"),
        ),
        gene_iobio=GeneIobioLicensePolicy(
            allowed_use=_req_allowed_use(gi, "allowed_use"),
            consent_version=_req_int(gi, "consent_version"),
            license_summary=_req_str(gi, "license_summary"),
            license_url=_req_str(gi, "license_url"),
            not_for_clinical_use=_req_bool(gi, "not_for_clinical_use"),
            vendor_contact=_req_str(gi, "vendor_contact"),
        ),
        paraphase=ParaphaseLicensePolicy(
            allowed_use=_req_allowed_use(pa, "allowed_use"),
            bsd_license=_req_str(pa, "bsd_license"),
            license_url=_req_str(pa, "license_url"),
            pacbio_license=_req_str(pa, "pacbio_license"),
            pacbio_required_platform_tag=_req_str(pa, "pacbio_required_platform_tag"),
            pinned_bsd_version=_req_str(pa, "pinned_bsd_version"),
        ),
    )
    ut = _req_obj(raw, "use_types")
    use_types = UseTypesPolicy(
        default_use_type=_req_use_type(ut, "default_use_type"),
        ordered_use_types=_req_allowed_use(ut, "ordered_use_types"),
    )
    return LicensesPolicy(
        pgs_catalog=pgs_catalog,
        readiness_terms_notice_key=_req_str(raw, "readiness_terms_notice_key"),
        resource_licenses=MappingProxyType(resource_licenses),
        tool_licenses=tool_licenses,
        use_types=use_types,
    )


def _parse_templates(
    obj: Mapping[str, object], key: str
) -> tuple[LineageLinkTemplate, ...]:
    raw_list = obj.get(key)
    if not isinstance(raw_list, list):
        raise ValueError(f"Expected array for key {key!r}")
    items: list[LineageLinkTemplate] = []
    for entry in raw_list:
        if not isinstance(entry, Mapping):
            raise ValueError(f"Template entry in {key!r} must be an object")
        e = cast(Mapping[str, object], entry)
        items.append(
            LineageLinkTemplate(
                id=_req_str(e, "id"),
                label=_req_str(e, "label"),
                url_template=_req_str(e, "url_template"),
            )
        )
    return tuple(items)


def _parse_str_tuple_map(
    obj: Mapping[str, object], key: str
) -> Mapping[str, tuple[str, ...]]:
    raw = _req_obj(obj, key)
    result: dict[str, tuple[str, ...]] = {}
    for k, v in sorted(raw.items()):
        if not isinstance(v, list) or not all(isinstance(item, str) for item in v):
            raise ValueError(f"Expected string array map for key {key!r}")
        result[k] = tuple(cast(list[str], v))
    return MappingProxyType(result)


def _parse_network_links(raw: Mapping[str, object]) -> NetworkLinksPolicy:
    docs = _req_obj(raw, "docs")
    ext = _req_obj(raw, "external_tools")
    lin = _req_obj(raw, "lineage_links")
    nm = _req_obj(raw, "network_modes")
    tr = _req_obj(raw, "transport")
    ordered_raw = _req_str_tuple(nm, "ordered_modes")
    for mode in ordered_raw:
        if mode not in _NETWORK_MODES:
            raise ValueError(f"Invalid network mode {mode!r} in ordered_modes")
    return NetworkLinksPolicy(
        docs=DocsLinksPolicy(
            app_devdocs_base_url=_req_str(docs, "app_devdocs_base_url"),
            app_docs_base_url=_req_str(docs, "app_docs_base_url"),
            cli_docs_base_url=_req_str(docs, "cli_docs_base_url"),
            diagnostic_doc=_req_str(docs, "diagnostic_doc"),
            documented_warnings=_req_str_tuple(docs, "documented_warnings"),
            site_base_url=_req_str(docs, "site_base_url"),
        ),
        external_tools=ExternalToolsPolicy(
            certification_base_url=_req_str(ext, "certification_base_url"),
            gene_iobio_builds=_req_str_map(ext, "gene_iobio_builds"),
            gene_iobio_consent_version=_req_int(ext, "gene_iobio_consent_version"),
            gene_iobio_url=_req_str(ext, "gene_iobio_url"),
            hirisplex_calculator_url=_req_str(ext, "hirisplex_calculator_url"),
            hirisplex_disclosure_key=_req_str(ext, "hirisplex_disclosure_key"),
            project_repository_url=_req_str(ext, "project_repository_url"),
        ),
        learn_doc_allowlist=_req_str_tuple(raw, "learn_doc_allowlist"),
        lineage_links=LineageLinksPolicy(
            max_haplogroup_length=_req_int(lin, "max_haplogroup_length"),
            mt_templates=_parse_templates(lin, "mt_templates"),
            tree_link_ids_mt=_parse_str_tuple_map(lin, "tree_link_ids_mt"),
            tree_link_ids_y=_parse_str_tuple_map(lin, "tree_link_ids_y"),
            unknown_haplogroups=_req_str_tuple(lin, "unknown_haplogroups"),
            y_templates=_parse_templates(lin, "y_templates"),
        ),
        network_modes=NetworkModesPolicy(
            default_cli_mode=_req_network_mode(nm, "default_cli_mode"),
            default_desktop_consent=_req_desktop_consent(nm, "default_desktop_consent"),
            ordered_modes=cast(tuple[NetworkMode, ...], ordered_raw),
            pending_effective_mode=_req_network_mode(nm, "pending_effective_mode"),
        ),
        transport=TransportPolicy(
            allow_host_wildcards=_req_bool(tr, "allow_host_wildcards"),
            allow_https_to_http_downgrade=_req_bool(
                tr, "allow_https_to_http_downgrade"
            ),
            allow_remote_input_query_or_credentials=_req_bool(
                tr, "allow_remote_input_query_or_credentials"
            ),
            allowed_http_schemes=_req_str_tuple(tr, "allowed_http_schemes"),
            allowed_remote_input_suffixes=_req_str_tuple(
                tr, "allowed_remote_input_suffixes"
            ),
        ),
    )


def _parse_protection(raw: Mapping[str, object]) -> ProtectionPolicy:
    cd = _req_obj(raw, "cohort_disclosure")
    de = _req_obj(raw, "destructive")
    fs = _req_obj(raw, "filesystem")
    oo = _req_obj(raw, "online_only")
    yg = _req_obj(raw, "y_dna_sex_gate")
    return ProtectionPolicy(
        cohort_disclosure=CohortDisclosurePolicy(
            beacon_refuse_below_minimums=_req_bool(cd, "beacon_refuse_below_minimums"),
            beacon_warning_key=_req_str(cd, "beacon_warning_key"),
            min_allele_count=_req_int(cd, "min_allele_count"),
            min_carriers=_req_int(cd, "min_carriers"),
            min_relatedness=_req_float(cd, "min_relatedness"),
            min_samples=_req_int(cd, "min_samples"),
        ),
        destructive=DestructivePolicy(
            conversion_required_code=_req_str(de, "conversion_required_code"),
            conversion_required_status=_req_str(de, "conversion_required_status"),
            conversion_requires_confirmed=_req_bool(
                de, "conversion_requires_confirmed"
            ),
            conversion_requires_idle_server=_req_bool(
                de, "conversion_requires_idle_server"
            ),
            default_allow_destructive=_req_bool(de, "default_allow_destructive"),
            default_allow_reference_removal=_req_bool(
                de, "default_allow_reference_removal"
            ),
            default_allow_removals=_req_bool(de, "default_allow_removals"),
            deletable_origin=_req_str(de, "deletable_origin"),
            destructive_disabled_code=_req_str(de, "destructive_disabled_code"),
            forbid_destructive_one_click_rerun=_req_bool(
                de, "forbid_destructive_one_click_rerun"
            ),
            lab_file_protected_code=_req_str(de, "lab_file_protected_code"),
            lab_file_protected_text_key=_req_str(de, "lab_file_protected_text_key"),
        ),
        filesystem=FilesystemProtectionPolicy(
            refuse_symlink_escape=_req_bool(fs, "refuse_symlink_escape"),
            refuse_unc_network_paths=_req_bool(fs, "refuse_unc_network_paths"),
        ),
        online_only=OnlineOnlyPolicy(
            default_allow_online_only=_req_bool(oo, "default_allow_online_only"),
            reference_unconfirmed_code=_req_str(oo, "reference_unconfirmed_code"),
            refusal_code=_req_str(oo, "refusal_code"),
            refusal_http_status=_req_int(oo, "refusal_http_status"),
            require_sha256_digest_binding=_req_bool(
                oo, "require_sha256_digest_binding"
            ),
        ),
        y_dna_sex_gate=YDnaSexGatePolicy(
            block_code=_req_str(yg, "block_code"),
            block_unless_forced_commands=_req_str_tuple(
                yg, "block_unless_forced_commands"
            ),
            block_unless_forced_operations=_req_str_tuple(
                yg, "block_unless_forced_operations"
            ),
            blocking_confidences=_req_str_tuple(yg, "blocking_confidences"),
            extract_female_warning_code=_req_str(yg, "extract_female_warning_code"),
            extract_skipped_warning_code=_req_str(yg, "extract_skipped_warning_code"),
            forced_warning_code=_req_str(yg, "forced_warning_code"),
            unknown_warning_code=_req_str(yg, "unknown_warning_code"),
            warn_only_commands=_req_str_tuple(yg, "warn_only_commands"),
            warn_only_targets=_req_str_tuple(yg, "warn_only_targets"),
        ),
    )


def _parse_privacy_redaction(raw: Mapping[str, object]) -> PrivacyRedactionPolicy:
    pr = _req_obj(raw, "problem_report")
    rs = _req_obj(raw, "remote_session")
    return PrivacyRedactionPolicy(
        problem_report=ProblemReportPolicy(
            allowed_url_host=_req_str(pr, "allowed_url_host"),
            allowed_url_path_regex=_req_str(pr, "allowed_url_path_regex"),
            allowed_url_scheme=_req_str(pr, "allowed_url_scheme"),
            default_log_lines=_req_int(pr, "default_log_lines"),
            description_field=_req_str(pr, "description_field"),
            diagnostics_field=_req_str(pr, "diagnostics_field"),
            draft_ttl_seconds=_req_int(pr, "draft_ttl_seconds"),
            issues_url=_req_str(pr, "issues_url"),
            labels=_req_str_tuple(pr, "labels"),
            max_drafts=_req_int(pr, "max_drafts"),
            max_title_length=_req_int(pr, "max_title_length"),
            max_url_length=_req_int(pr, "max_url_length"),
            min_url_length=_req_int(pr, "min_url_length"),
            min_username_length=_req_int(pr, "min_username_length"),
            redact_home_dir=_req_bool(pr, "redact_home_dir"),
            redact_username=_req_bool(pr, "redact_username"),
            require_network_activity=_req_str(pr, "require_network_activity"),
            shareable_metrics_regex=_req_str(pr, "shareable_metrics_regex"),
            template=_req_str(pr, "template"),
        ),
        remote_session=RemoteSessionPolicy(
            allowed_get_exact=_req_str_tuple(rs, "allowed_get_exact"),
            allowed_get_patterns=_req_str_tuple(rs, "allowed_get_patterns"),
            allowed_head_patterns=_req_str_tuple(rs, "allowed_head_patterns"),
            allowed_post_exact=_req_str_tuple(rs, "allowed_post_exact"),
            allowed_post_patterns=_req_str_tuple(rs, "allowed_post_patterns"),
            redacted_headers=_req_str_tuple(rs, "redacted_headers"),
            redacted_job_fields=_req_str_tuple(rs, "redacted_job_fields"),
            redacted_settings_network_mode=_req_network_mode(
                rs, "redacted_settings_network_mode"
            ),
            strip_filesystem_paths_to_basename=_req_bool(
                rs, "strip_filesystem_paths_to_basename"
            ),
            suppressed_code=_req_str(rs, "suppressed_code"),
            suppressed_text_key=_req_str(rs, "suppressed_text_key"),
        ),
    )


def _parse_limits(raw: Mapping[str, object]) -> LimitsPolicy:
    art = _req_obj(raw, "artifacts")
    auth = _req_obj(raw, "auth")
    csp = _req_obj(raw, "csp")
    http = _req_obj(raw, "http")
    jobs = _req_obj(raw, "jobs")
    lib = _req_obj(raw, "library")
    mcp = _req_obj(raw, "mcp")
    photo = _req_obj(raw, "person_photo")
    qt = _req_obj(raw, "quality_thresholds")
    qry = _req_obj(raw, "queries")
    st = _req_obj(raw, "storage")
    vw = _req_obj(raw, "viewer")
    return LimitsPolicy(
        artifacts=ArtifactsLimitsPolicy(
            inline_content_types=_req_str_map(art, "inline_content_types"),
            max_filename_chars=_req_int(art, "max_filename_chars"),
            max_inline_bytes=_req_int(art, "max_inline_bytes"),
            system_openable_extra_extensions=_req_str_tuple(
                art, "system_openable_extra_extensions"
            ),
        ),
        auth=AuthLimitsPolicy(
            api_token_header=_req_str(auth, "api_token_header"),
            credential_file_mode_octal=_req_str(auth, "credential_file_mode_octal"),
            file_navigation_cookie=_req_str(auth, "file_navigation_cookie"),
            file_navigation_lifetime_seconds=_req_int(
                auth, "file_navigation_lifetime_seconds"
            ),
            last_seen_persist_interval_seconds=_req_int(
                auth, "last_seen_persist_interval_seconds"
            ),
            max_active_sessions=_req_int(auth, "max_active_sessions"),
            max_attempts_per_ip=_req_int(auth, "max_attempts_per_ip"),
            max_global_attempts=_req_int(auth, "max_global_attempts"),
            max_remote_password_length=_req_int(auth, "max_remote_password_length"),
            min_api_token_length=_req_int(auth, "min_api_token_length"),
            min_remote_password_length=_req_int(auth, "min_remote_password_length"),
            rate_limit_window_seconds=_req_int(auth, "rate_limit_window_seconds"),
            remote_session_cookie=_req_str(auth, "remote_session_cookie"),
            scrypt_key_len=_req_int(auth, "scrypt_key_len"),
            scrypt_ln=_req_int(auth, "scrypt_ln"),
            scrypt_p=_req_int(auth, "scrypt_p"),
            scrypt_r=_req_int(auth, "scrypt_r"),
            scrypt_salt_len=_req_int(auth, "scrypt_salt_len"),
            session_lifetime_seconds=_req_int(auth, "session_lifetime_seconds"),
        ),
        csp=CspLimitsPolicy(
            app=_req_str(csp, "app"),
            artifact_sandbox=_req_str(csp, "artifact_sandbox"),
        ),
        http=HttpLimitsPolicy(
            body_timeout_seconds=_req_int(http, "body_timeout_seconds"),
            error_drain_max_bytes=_req_int(http, "error_drain_max_bytes"),
            error_drain_timeout_seconds=_req_int(http, "error_drain_timeout_seconds"),
            header_timeout_max_seconds=_req_int(http, "header_timeout_max_seconds"),
            header_timeout_min_seconds=_req_float(http, "header_timeout_min_seconds"),
            header_timeout_seconds=_req_int(http, "header_timeout_seconds"),
            input_timeout_seconds=_req_int(http, "input_timeout_seconds"),
            login_body_read_timeout_seconds=_req_int(
                http, "login_body_read_timeout_seconds"
            ),
            max_body_bytes=_req_int(http, "max_body_bytes"),
            max_concurrency=_req_int(http, "max_concurrency"),
            max_connections_default=_req_int(http, "max_connections_default"),
            max_connections_max=_req_int(http, "max_connections_max"),
            upstream_response_header_timeout_seconds=_req_int(
                http, "upstream_response_header_timeout_seconds"
            ),
            write_timeout_seconds=_req_int(http, "write_timeout_seconds"),
        ),
        jobs=JobsLimitsPolicy(
            classic_max_recent_actions=_req_int(jobs, "classic_max_recent_actions"),
            classic_max_session_entries=_req_int(jobs, "classic_max_session_entries"),
            default_max_log_bytes=_req_int(jobs, "default_max_log_bytes"),
            history_max_bytes=_req_int(jobs, "history_max_bytes"),
            history_min_jobs=_req_int(jobs, "history_min_jobs"),
            log_preview_max_bytes=_req_int(jobs, "log_preview_max_bytes"),
            log_preview_tail_lines=_req_int(jobs, "log_preview_tail_lines"),
            max_concurrent_preflight=_req_int(jobs, "max_concurrent_preflight"),
            max_finished_jobs=_req_int(jobs, "max_finished_jobs"),
            max_history_remove_ids=_req_int(jobs, "max_history_remove_ids"),
            max_job_events=_req_int(jobs, "max_job_events"),
            max_job_id_length=_req_int(jobs, "max_job_id_length"),
            max_rerun_approvals=_req_int(jobs, "max_rerun_approvals"),
            max_rerun_plan_bytes=_req_int(jobs, "max_rerun_plan_bytes"),
            max_wait_seconds=_req_int(jobs, "max_wait_seconds"),
            preflight_timeout_seconds=_req_int(jobs, "preflight_timeout_seconds"),
            rerun_approval_lifetime_seconds=_req_int(
                jobs, "rerun_approval_lifetime_seconds"
            ),
            server_max_downloads=_req_int(jobs, "server_max_downloads"),
            server_max_jobs=_req_int(jobs, "server_max_jobs"),
            sse_keepalive_seconds=_req_int(jobs, "sse_keepalive_seconds"),
        ),
        library=LibraryLimitsPolicy(
            max_browse_entries=_req_int(lib, "max_browse_entries"),
            max_browse_path_depth=_req_int(lib, "max_browse_path_depth"),
            max_browse_path_length=_req_int(lib, "max_browse_path_length"),
            max_catalog_bytes=_req_int(lib, "max_catalog_bytes"),
            max_depth=_req_int(lib, "max_depth"),
            max_entries=_req_int(lib, "max_entries"),
            max_files=_req_int(lib, "max_files"),
            max_ownership_bytes=_req_int(lib, "max_ownership_bytes"),
            max_ownership_depth=_req_int(lib, "max_ownership_depth"),
            max_ownership_folders=_req_int(lib, "max_ownership_folders"),
            max_registry_bytes=_req_int(lib, "max_registry_bytes"),
            max_registry_records=_req_int(lib, "max_registry_records"),
            max_remembered_paths=_req_int(lib, "max_remembered_paths"),
            max_workspace_bytes=_req_int(lib, "max_workspace_bytes"),
            ownership_timeout_seconds=_req_int(lib, "ownership_timeout_seconds"),
        ),
        mcp=McpLimitsPolicy(
            input_timeout_seconds=_req_int(mcp, "input_timeout_seconds"),
            max_body_bytes=_req_int(mcp, "max_body_bytes"),
            max_concurrent_calls=_req_int(mcp, "max_concurrent_calls"),
            max_sessions=_req_int(mcp, "max_sessions"),
            max_wait_seconds=_req_int(mcp, "max_wait_seconds"),
            session_ttl_seconds=_req_int(mcp, "session_ttl_seconds"),
        ),
        person_photo=PersonPhotoLimitsPolicy(
            allowed_extensions=_req_str_tuple(photo, "allowed_extensions"),
            allowed_media_types=_req_str_tuple(photo, "allowed_media_types"),
            max_bytes=_req_int(photo, "max_bytes"),
            sniff_bytes=_req_int(photo, "sniff_bytes"),
        ),
        quality_thresholds=QualityThresholdsPolicy(
            ancestry_min_shown_fraction=_req_float(qt, "ancestry_min_shown_fraction"),
            confidence_high_depth=_req_int(qt, "confidence_high_depth"),
            confidence_high_gq=_req_int(qt, "confidence_high_gq"),
            confidence_min_depth=_req_int(qt, "confidence_min_depth"),
            confidence_min_gq=_req_int(qt, "confidence_min_gq"),
            pgs_keep_ambiguous=_req_bool(qt, "pgs_keep_ambiguous"),
            pgs_min_match=_req_float(qt, "pgs_min_match"),
            qc_max_contamination=_req_float(qt, "qc_max_contamination"),
            qc_min_diploid_depth=_req_int(qt, "qc_min_diploid_depth"),
            qc_min_haploid_depth=_req_int(qt, "qc_min_haploid_depth"),
            roh_flag_min_markers=_req_int(qt, "roh_flag_min_markers"),
            roh_flag_min_quality=_req_int(qt, "roh_flag_min_quality"),
            roh_froh_min_bp=_req_int(qt, "roh_froh_min_bp"),
            roh_long_bp=_req_int(qt, "roh_long_bp"),
        ),
        queries=QueriesLimitsPolicy(
            default_rows=_req_int(qry, "default_rows"),
            max_json_bytes=_req_int(qry, "max_json_bytes"),
            max_manifest_findings=_req_int(qry, "max_manifest_findings"),
            max_relatedness_table_bytes=_req_int(qry, "max_relatedness_table_bytes"),
            max_result_card_bytes=_req_int(qry, "max_result_card_bytes"),
            max_result_document_bytes=_req_int(qry, "max_result_document_bytes"),
            max_rows=_req_int(qry, "max_rows"),
            max_scan_rows=_req_int(qry, "max_scan_rows"),
            max_scan_seconds=_req_int(qry, "max_scan_seconds"),
            max_sql_steps=_req_int(qry, "max_sql_steps"),
            max_tsv_line_bytes=_req_int(qry, "max_tsv_line_bytes"),
        ),
        storage=StorageLimitsPolicy(
            download_attempts=_req_int(st, "download_attempts"),
            download_cache_ttl_seconds=_req_int(st, "download_cache_ttl_seconds"),
            download_timeout_seconds=_req_int(st, "download_timeout_seconds"),
            remote_max_index_bytes=_req_int(st, "remote_max_index_bytes"),
            run_log_kept_runs=_req_int(st, "run_log_kept_runs"),
            running_log_idle_seconds=_req_int(st, "running_log_idle_seconds"),
            working_copy_idle_hours=_req_int(st, "working_copy_idle_hours"),
            working_copy_max_size_gib=_req_int(st, "working_copy_max_size_gib"),
        ),
        viewer=ViewerLimitsPolicy(
            max_closed_range_bytes=_req_int(vw, "max_closed_range_bytes"),
            max_fallback_bytes=_req_int(vw, "max_fallback_bytes"),
            max_gene_table_bytes=_req_int(vw, "max_gene_table_bytes"),
            max_genes=_req_int(vw, "max_genes"),
            remote_head_timeout_seconds=_req_int(vw, "remote_head_timeout_seconds"),
            remote_max_grants=_req_int(vw, "remote_max_grants"),
        ),
    )


def _parse_region(raw: Mapping[str, object]) -> RegionOverlay:
    region_code = _req_str(raw, "region_code")
    if region_code not in SUPPORTED_REGIONS:
        raise ValueError(f"Unsupported region_code {region_code!r}")
    floor_raw = raw.get("cohort_disclosure_floor")
    floor: CohortDisclosureFloor | None
    if floor_raw is None:
        floor = None
    elif isinstance(floor_raw, Mapping):
        fl = cast(Mapping[str, object], floor_raw)
        floor = CohortDisclosureFloor(
            min_allele_count=_opt_int(fl, "min_allele_count"),
            min_carriers=_opt_int(fl, "min_carriers"),
            min_relatedness=_opt_float(fl, "min_relatedness"),
            min_samples=_opt_int(fl, "min_samples"),
        )
    else:
        raise ValueError("cohort_disclosure_floor must be an object or null")
    return RegionOverlay(
        clinical_lab_accreditation=_req_str(raw, "clinical_lab_accreditation"),
        clinical_lab_example=_req_str(raw, "clinical_lab_example"),
        cohort_disclosure_floor=floor,
        region_code=region_code,
    )


def _parse_locale(raw: Mapping[str, object]) -> LocaleBundle:
    loc = _req_str(raw, "locale")
    if loc not in SUPPORTED_LOCALES:
        raise ValueError(f"Unsupported locale {loc!r}")
    return LocaleBundle(
        locale=loc,
        strings=_req_str_map(raw, "strings"),
    )


def _apply_region_floor(
    protection: ProtectionPolicy, region: RegionOverlay
) -> ProtectionPolicy:
    floor = region.cohort_disclosure_floor
    if floor is None:
        return protection
    cd = protection.cohort_disclosure
    updated = CohortDisclosurePolicy(
        beacon_refuse_below_minimums=cd.beacon_refuse_below_minimums,
        beacon_warning_key=cd.beacon_warning_key,
        min_allele_count=max(
            cd.min_allele_count,
            floor.min_allele_count
            if floor.min_allele_count is not None
            else cd.min_allele_count,
        ),
        min_carriers=max(
            cd.min_carriers,
            floor.min_carriers if floor.min_carriers is not None else cd.min_carriers,
        ),
        min_relatedness=max(
            cd.min_relatedness,
            floor.min_relatedness
            if floor.min_relatedness is not None
            else cd.min_relatedness,
        ),
        min_samples=max(
            cd.min_samples,
            floor.min_samples if floor.min_samples is not None else cd.min_samples,
        ),
    )
    return replace(protection, cohort_disclosure=updated)


def _format_canonical_float(value: float) -> str:
    """Format an IEEE-754 float64 per RFC 8785 Section 3.2.2.3 (ECMAScript)."""
    if not math.isfinite(value):
        raise ValueError(f"Non-finite float {value!r} cannot be canonicalized")
    if value == 0.0:
        return "0"
    sign = "-" if value < 0 else ""
    raw = repr(abs(value))
    if "e" in raw or "E" in raw:
        mant, exp_str = raw.lower().split("e", 1)
        exp = int(exp_str)
    else:
        mant, exp = raw, 0
    if "." in mant:
        int_part, frac_part = mant.split(".", 1)
        digits_raw = int_part + frac_part
        scale = exp - len(frac_part)
    else:
        digits_raw = mant
        scale = exp
    digits_raw = digits_raw.lstrip("0")
    digits = digits_raw.rstrip("0")
    scale += len(digits_raw) - len(digits)
    k = len(digits)
    n = scale + k
    if k <= n <= 21:
        return sign + digits + ("0" * (n - k))
    if 0 < n <= 21:
        return f"{sign}{digits[:n]}.{digits[n:]}"
    if -6 < n <= 0:
        return f"{sign}0.{'0' * (-n)}{digits}"
    mantissa = digits if k == 1 else f"{digits[0]}.{digits[1:]}"
    exp_val = n - 1
    exp_sign = "+" if exp_val >= 0 else "-"
    return f"{sign}{mantissa}e{exp_sign}{abs(exp_val)}"


def _encode_canonical_json(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_canonical_float(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if is_dataclass(value) and not isinstance(value, type):
        parts = [
            f"{json.dumps(f.name, ensure_ascii=False)}:{_encode_canonical_json(getattr(value, f.name))}"
            for f in sorted(fields(value), key=lambda item: item.name)
        ]
        return "{" + ",".join(parts) + "}"
    if isinstance(value, Mapping):
        parts = [
            f"{json.dumps(str(k), ensure_ascii=False)}:{_encode_canonical_json(v)}"
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
        ]
        return "{" + ",".join(parts) + "}"
    if isinstance(value, (tuple, list)):
        return "[" + ",".join(_encode_canonical_json(item) for item in value) + "]"
    raise TypeError(f"Unsupported canonical JSON value type {type(value).__name__}")


def canonical_policy_json(policy: ResolvedPolicy) -> str:
    """Serialize a resolved policy (excluding digest) to RFC 8785 canonical UTF-8 JSON."""
    payload: dict[str, object] = {
        "clinical": policy.clinical,
        "limits": policy.limits,
        "licenses": policy.licenses,
        "locale": policy.locale,
        "network_links": policy.network_links,
        "privacy_redaction": policy.privacy_redaction,
        "protection": policy.protection,
        "region": policy.region,
        "resolved_disclaimers": policy.resolved_disclaimers,
        "resolved_texts": policy.resolved_texts,
        "schema_version": policy.schema_version,
    }
    return _encode_canonical_json(payload)


def compute_policy_digest(policy: ResolvedPolicy) -> str:
    """Compute the canonical SHA-256 hex digest of a resolved policy."""
    return hashlib.sha256(canonical_policy_json(policy).encode("utf-8")).hexdigest()


def _validate_all_text_references(
    *,
    clinical: ClinicalPolicy,
    licenses: LicensesPolicy,
    network_links: NetworkLinksPolicy,
    privacy_redaction: PrivacyRedactionPolicy,
    protection: ProtectionPolicy,
    resolved_texts: Mapping[str, str],
) -> None:
    required_refs = (
        (
            "clinical.health_gate.acknowledge_text_key",
            clinical.health_gate.acknowledge_text_key,
        ),
        ("clinical.health_gate.body_text_key", clinical.health_gate.body_text_key),
        ("clinical.health_gate.once_text_key", clinical.health_gate.once_text_key),
        ("clinical.health_gate.title_text_key", clinical.health_gate.title_text_key),
        ("clinical.lab_example_suffix", "clinical.lab_example_suffix"),
        ("licenses.readiness_terms_notice_key", licenses.readiness_terms_notice_key),
        (
            "network_links.external_tools.hirisplex_disclosure_key",
            network_links.external_tools.hirisplex_disclosure_key,
        ),
        (
            "privacy_redaction.remote_session.suppressed_text_key",
            privacy_redaction.remote_session.suppressed_text_key,
        ),
        (
            "protection.cohort_disclosure.beacon_warning_key",
            protection.cohort_disclosure.beacon_warning_key,
        ),
        (
            "protection.destructive.lab_file_protected_text_key",
            protection.destructive.lab_file_protected_text_key,
        ),
    )
    for owner, key in required_refs:
        if key not in resolved_texts:
            raise ValueError(f"{owner} references missing locale key {key!r}")


def load_policy(
    *,
    region: str | None = None,
    locale: str | None = None,
    os_locale: str | None = None,
    policy_root: Path | None = None,
) -> ResolvedPolicy:
    """Load and resolve the central policy using defaults -> regions -> locales."""
    root: Path | resources.abc.Traversable = (
        policy_root if policy_root is not None else _policy_resource_root()
    )
    effective_os_locale = (
        system_locale_tag() if os_locale is None else _validate_locale_tag(os_locale)
    )
    resolved_region_code = detect_policy_region(
        effective_os_locale, policy_region=region
    )
    resolved_locale_code = normalize_policy_locale(
        effective_os_locale if locale is None else locale
    )

    defaults_dir = root.joinpath("defaults")
    clinical = _parse_clinical(
        _read_json_object(defaults_dir.joinpath("clinical.json"), "clinical")
    )
    licenses = _parse_licenses(
        _read_json_object(defaults_dir.joinpath("licenses.json"), "licenses")
    )
    network_links = _parse_network_links(
        _read_json_object(defaults_dir.joinpath("network_links.json"), "network_links")
    )
    protection = _parse_protection(
        _read_json_object(defaults_dir.joinpath("protection.json"), "protection")
    )
    privacy_redaction = _parse_privacy_redaction(
        _read_json_object(
            defaults_dir.joinpath("privacy_redaction.json"), "privacy_redaction"
        )
    )
    limits = _parse_limits(
        _read_json_object(defaults_dir.joinpath("limits.json"), "limits")
    )

    region_path = root.joinpath("regions", f"{resolved_region_code}.json")
    region_overlay = _parse_region(_read_json_object(region_path, "region"))
    if region_overlay.region_code != resolved_region_code:
        raise ValueError(
            f"{region_path}: region_code {region_overlay.region_code!r} "
            f"does not match {resolved_region_code!r}"
        )
    protection = _apply_region_floor(protection, region_overlay)

    base_locale_path = root.joinpath("locales", "en.json")
    base_locale = _parse_locale(_read_json_object(base_locale_path, "locale"))
    if base_locale.locale != "en":
        raise ValueError(
            f"{base_locale_path}: locale {base_locale.locale!r} does not match 'en'"
        )
    merged_strings: dict[str, str] = dict(base_locale.strings)
    if resolved_locale_code != "en":
        target_locale_path = root.joinpath("locales", f"{resolved_locale_code}.json")
        target_locale = _parse_locale(_read_json_object(target_locale_path, "locale"))
        if target_locale.locale != resolved_locale_code:
            raise ValueError(
                f"{target_locale_path}: locale {target_locale.locale!r} "
                f"does not match {resolved_locale_code!r}"
            )
        merged_strings.update(target_locale.strings)

    if "clinical.lab_example_suffix" not in merged_strings:
        raise ValueError(
            "clinical.lab_example_suffix references missing locale key "
            "'clinical.lab_example_suffix'"
        )
    suffix_template = merged_strings["clinical.lab_example_suffix"]
    clinical_lab_suffix = (
        suffix_template.replace("{example}", region_overlay.clinical_lab_example)
        if region_overlay.clinical_lab_example
        else ""
    )

    resolved_texts: dict[str, str] = {}
    for key in sorted(merged_strings):
        text = merged_strings[key]
        text = text.replace("{clinical_lab_suffix}", clinical_lab_suffix)
        text = text.replace(
            "{clinical_lab_accreditation}", region_overlay.clinical_lab_accreditation
        )
        resolved_texts[key] = text

    resolved_disclaimers: dict[str, str] = {}
    for disc_id, rule in sorted(clinical.disclaimers.items()):
        if rule.text_key not in resolved_texts:
            raise ValueError(
                f"Disclaimer {disc_id!r} references missing locale key {rule.text_key!r}"
            )
        resolved_disclaimers[disc_id] = resolved_texts[rule.text_key]
    _validate_all_text_references(
        clinical=clinical,
        licenses=licenses,
        network_links=network_links,
        privacy_redaction=privacy_redaction,
        protection=protection,
        resolved_texts=resolved_texts,
    )

    unresolved_digest = ResolvedPolicy(
        clinical=clinical,
        digest="",
        limits=limits,
        licenses=licenses,
        locale=resolved_locale_code,
        network_links=network_links,
        privacy_redaction=privacy_redaction,
        protection=protection,
        region=region_overlay,
        resolved_disclaimers=MappingProxyType(resolved_disclaimers),
        resolved_texts=MappingProxyType(resolved_texts),
        schema_version=1,
    )
    return replace(unresolved_digest, digest=compute_policy_digest(unresolved_digest))


@lru_cache(maxsize=1)
def load_default_policy() -> ResolvedPolicy:
    """Return the cached canonical default policy snapshot (region='default', locale='en')."""
    return load_policy(region="default", locale="en", os_locale="en")
