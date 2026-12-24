"""Typed frozen policy models matching policy/schemas/policy.1.schema.json."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

PolicyRegionCode = Literal["default", "US", "EU", "GB"]
PolicyLocaleCode = Literal["en", "de", "fr", "pt-BR"]
NetworkMode = Literal["off", "low", "full"]
DesktopConsentState = Literal["pending", "accepted", "deferred"]
UseType = Literal["personal", "academic", "commercial"]
LicenseStatus = Literal["verified", "unverified"]
CommercialStatus = Literal["allowed", "restricted", "unverified"]
UseDecision = Literal["allowed", "disallowed", "unverified"]


@dataclass(frozen=True)
class ConsentVersions:
    dorado_license: int
    first_launch_network: int
    gene_iobio: int
    health_gate: int
    hirisplex_upload: int
    problem_report: int
    remote_viewer: int


@dataclass(frozen=True)
class DisclaimerRule:
    opt_in_api_field: str
    opt_in_cli_flag: str
    requires_opt_in: bool
    text_key: str


@dataclass(frozen=True)
class HealthGatePolicy:
    acknowledge_text_key: str
    body_text_key: str
    consent_version: int
    gated_tasks: tuple[str, ...]
    once_text_key: str
    storage_key: str
    title_text_key: str
    ungated_advanced_tasks: tuple[str, ...]


@dataclass(frozen=True)
class ClinicalPolicy:
    consent_versions: ConsentVersions
    disclaimers: Mapping[str, DisclaimerRule]
    health_gate: HealthGatePolicy


@dataclass(frozen=True)
class UseTypesPolicy:
    default_use_type: UseType
    ordered_use_types: tuple[UseType, ...]


@dataclass(frozen=True)
class PgsRestrictedScoreEntry:
    allowed_use: tuple[UseType, ...]
    license_url: str
    summary: str


@dataclass(frozen=True)
class PgsCatalogPolicy:
    academic_only_license_regex: str
    attribution_license_regex: str
    catalog_origin: str
    curated_scores: Mapping[str, str]
    default_license: str
    noncommercial_license_regex: str
    noncommercial_negation_regex: str
    restricted_scores: Mapping[str, PgsRestrictedScoreEntry]
    weights_root: str


@dataclass(frozen=True)
class ResourceLicenseEntry:
    allowed_use: tuple[UseType, ...]
    attribution: str
    commercial_status: CommercialStatus
    license: str
    license_url: str
    redistributable: bool
    restrictions: str
    summary: str
    use_status: LicenseStatus


@dataclass(frozen=True)
class CyriusLicensePolicy:
    allowed_use: tuple[UseType, ...]
    bundle_allowed: bool
    license_name: str
    license_url: str
    noncommercial_only: bool
    note: str
    pinned_version: str


@dataclass(frozen=True)
class DoradoLicensePolicy:
    allowed_use: tuple[UseType, ...]
    consent_version: int
    name: str
    requires_acceptance: bool
    terms: str
    url: str


@dataclass(frozen=True)
class GeneIobioLicensePolicy:
    allowed_use: tuple[UseType, ...]
    consent_version: int
    license_summary: str
    license_url: str
    not_for_clinical_use: bool
    vendor_contact: str


@dataclass(frozen=True)
class ParaphaseLicensePolicy:
    allowed_use: tuple[UseType, ...]
    bsd_license: str
    license_url: str
    pacbio_license: str
    pacbio_required_platform_tag: str
    pinned_bsd_version: str


@dataclass(frozen=True)
class ToolLicensesPolicy:
    cyrius: CyriusLicensePolicy
    dorado: DoradoLicensePolicy
    gene_iobio: GeneIobioLicensePolicy
    paraphase: ParaphaseLicensePolicy


@dataclass(frozen=True)
class LicensesPolicy:
    pgs_catalog: PgsCatalogPolicy
    readiness_terms_notice_key: str
    resource_licenses: Mapping[str, ResourceLicenseEntry]
    tool_licenses: ToolLicensesPolicy
    use_types: UseTypesPolicy


@dataclass(frozen=True)
class DocsLinksPolicy:
    app_devdocs_base_url: str
    app_docs_base_url: str
    cli_docs_base_url: str
    diagnostic_doc: str
    documented_warnings: tuple[str, ...]
    site_base_url: str


@dataclass(frozen=True)
class ExternalToolsPolicy:
    certification_base_url: str
    gene_iobio_builds: Mapping[str, str]
    gene_iobio_consent_version: int
    gene_iobio_url: str
    hirisplex_calculator_url: str
    hirisplex_disclosure_key: str
    project_repository_url: str


@dataclass(frozen=True)
class LineageLinkTemplate:
    id: str
    label: str
    url_template: str


@dataclass(frozen=True)
class LineageLinksPolicy:
    max_haplogroup_length: int
    mt_templates: tuple[LineageLinkTemplate, ...]
    tree_link_ids_mt: Mapping[str, tuple[str, ...]]
    tree_link_ids_y: Mapping[str, tuple[str, ...]]
    unknown_haplogroups: tuple[str, ...]
    y_templates: tuple[LineageLinkTemplate, ...]


@dataclass(frozen=True)
class NetworkModesPolicy:
    default_cli_mode: NetworkMode
    default_desktop_consent: DesktopConsentState
    ordered_modes: tuple[NetworkMode, ...]
    pending_effective_mode: NetworkMode


@dataclass(frozen=True)
class TransportPolicy:
    allow_host_wildcards: bool
    allow_https_to_http_downgrade: bool
    allow_remote_input_query_or_credentials: bool
    allowed_http_schemes: tuple[str, ...]
    allowed_remote_input_suffixes: tuple[str, ...]


@dataclass(frozen=True)
class NetworkLinksPolicy:
    docs: DocsLinksPolicy
    external_tools: ExternalToolsPolicy
    learn_doc_allowlist: tuple[str, ...]
    lineage_links: LineageLinksPolicy
    network_modes: NetworkModesPolicy
    transport: TransportPolicy


@dataclass(frozen=True)
class CohortDisclosurePolicy:
    beacon_refuse_below_minimums: bool
    beacon_warning_key: str
    min_allele_count: int
    min_carriers: int
    min_relatedness: float
    min_samples: int


@dataclass(frozen=True)
class DestructivePolicy:
    conversion_required_code: str
    conversion_required_status: str
    conversion_requires_confirmed: bool
    conversion_requires_idle_server: bool
    default_allow_destructive: bool
    default_allow_reference_removal: bool
    default_allow_removals: bool
    deletable_origin: str
    destructive_disabled_code: str
    forbid_destructive_one_click_rerun: bool
    lab_file_protected_code: str
    lab_file_protected_text_key: str


@dataclass(frozen=True)
class FilesystemProtectionPolicy:
    refuse_symlink_escape: bool
    refuse_unc_network_paths: bool


@dataclass(frozen=True)
class OnlineOnlyPolicy:
    default_allow_online_only: bool
    reference_unconfirmed_code: str
    refusal_code: str
    refusal_http_status: int
    require_sha256_digest_binding: bool


@dataclass(frozen=True)
class YDnaSexGatePolicy:
    block_code: str
    block_unless_forced_commands: tuple[str, ...]
    block_unless_forced_operations: tuple[str, ...]
    blocking_confidences: tuple[str, ...]
    extract_female_warning_code: str
    extract_skipped_warning_code: str
    forced_warning_code: str
    unknown_warning_code: str
    warn_only_commands: tuple[str, ...]
    warn_only_targets: tuple[str, ...]


@dataclass(frozen=True)
class ProtectionPolicy:
    cohort_disclosure: CohortDisclosurePolicy
    destructive: DestructivePolicy
    filesystem: FilesystemProtectionPolicy
    online_only: OnlineOnlyPolicy
    y_dna_sex_gate: YDnaSexGatePolicy


@dataclass(frozen=True)
class ProblemReportPolicy:
    allowed_url_host: str
    allowed_url_path_regex: str
    allowed_url_scheme: str
    default_log_lines: int
    description_field: str
    diagnostics_field: str
    draft_ttl_seconds: int
    issues_url: str
    labels: tuple[str, ...]
    max_drafts: int
    max_title_length: int
    max_url_length: int
    min_url_length: int
    min_username_length: int
    redact_home_dir: bool
    redact_username: bool
    require_network_activity: str
    shareable_metrics_regex: str
    template: str


@dataclass(frozen=True)
class RemoteSessionPolicy:
    allowed_get_exact: tuple[str, ...]
    allowed_get_patterns: tuple[str, ...]
    allowed_head_patterns: tuple[str, ...]
    allowed_post_exact: tuple[str, ...]
    allowed_post_patterns: tuple[str, ...]
    redacted_headers: tuple[str, ...]
    redacted_job_fields: tuple[str, ...]
    redacted_settings_network_mode: NetworkMode
    strip_filesystem_paths_to_basename: bool
    suppressed_code: str
    suppressed_text_key: str


@dataclass(frozen=True)
class PrivacyRedactionPolicy:
    problem_report: ProblemReportPolicy
    remote_session: RemoteSessionPolicy


@dataclass(frozen=True)
class ArtifactsLimitsPolicy:
    inline_content_types: Mapping[str, str]
    max_filename_chars: int
    max_inline_bytes: int
    system_openable_extra_extensions: tuple[str, ...]


@dataclass(frozen=True)
class AuthLimitsPolicy:
    api_token_header: str
    credential_file_mode_octal: str
    file_navigation_cookie: str
    file_navigation_lifetime_seconds: int
    last_seen_persist_interval_seconds: int
    max_active_sessions: int
    max_attempts_per_ip: int
    max_global_attempts: int
    max_remote_password_length: int
    min_api_token_length: int
    min_remote_password_length: int
    rate_limit_window_seconds: int
    remote_session_cookie: str
    scrypt_key_len: int
    scrypt_ln: int
    scrypt_p: int
    scrypt_r: int
    scrypt_salt_len: int
    session_lifetime_seconds: int


@dataclass(frozen=True)
class CspLimitsPolicy:
    app: str
    artifact_sandbox: str


@dataclass(frozen=True)
class HttpLimitsPolicy:
    body_timeout_seconds: int
    error_drain_max_bytes: int
    error_drain_timeout_seconds: int
    header_timeout_max_seconds: int
    header_timeout_min_seconds: float
    header_timeout_seconds: int
    input_timeout_seconds: int
    login_body_read_timeout_seconds: int
    max_body_bytes: int
    max_concurrency: int
    max_connections_default: int
    max_connections_max: int
    upstream_response_header_timeout_seconds: int
    write_timeout_seconds: int


@dataclass(frozen=True)
class JobsLimitsPolicy:
    classic_max_recent_actions: int
    classic_max_session_entries: int
    default_max_log_bytes: int
    history_max_bytes: int
    history_min_jobs: int
    log_preview_max_bytes: int
    log_preview_tail_lines: int
    max_concurrent_preflight: int
    max_finished_jobs: int
    max_history_remove_ids: int
    max_job_events: int
    max_job_id_length: int
    max_rerun_approvals: int
    max_rerun_plan_bytes: int
    max_wait_seconds: int
    preflight_timeout_seconds: int
    rerun_approval_lifetime_seconds: int
    server_max_downloads: int
    server_max_jobs: int
    sse_keepalive_seconds: int


@dataclass(frozen=True)
class LibraryLimitsPolicy:
    max_browse_entries: int
    max_browse_path_depth: int
    max_browse_path_length: int
    max_catalog_bytes: int
    max_depth: int
    max_entries: int
    max_files: int
    max_ownership_bytes: int
    max_ownership_depth: int
    max_ownership_folders: int
    max_registry_bytes: int
    max_registry_records: int
    max_remembered_paths: int
    max_workspace_bytes: int
    ownership_timeout_seconds: int


@dataclass(frozen=True)
class McpLimitsPolicy:
    input_timeout_seconds: int
    max_body_bytes: int
    max_concurrent_calls: int
    max_sessions: int
    max_wait_seconds: int
    session_ttl_seconds: int


@dataclass(frozen=True)
class PersonPhotoLimitsPolicy:
    allowed_extensions: tuple[str, ...]
    allowed_media_types: tuple[str, ...]
    max_bytes: int
    sniff_bytes: int


@dataclass(frozen=True)
class QualityThresholdsPolicy:
    ancestry_min_shown_fraction: float
    confidence_high_depth: int
    confidence_high_gq: int
    confidence_min_depth: int
    confidence_min_gq: int
    pgs_keep_ambiguous: bool
    pgs_min_match: float
    qc_max_contamination: float
    qc_min_diploid_depth: int
    qc_min_haploid_depth: int
    roh_flag_min_markers: int
    roh_flag_min_quality: int
    roh_froh_min_bp: int
    roh_long_bp: int


@dataclass(frozen=True)
class QueriesLimitsPolicy:
    default_rows: int
    max_json_bytes: int
    max_manifest_findings: int
    max_relatedness_table_bytes: int
    max_result_card_bytes: int
    max_result_document_bytes: int
    max_rows: int
    max_scan_rows: int
    max_scan_seconds: int
    max_sql_steps: int
    max_tsv_line_bytes: int


@dataclass(frozen=True)
class StorageLimitsPolicy:
    download_attempts: int
    download_cache_ttl_seconds: int
    download_timeout_seconds: int
    remote_max_index_bytes: int
    run_log_kept_runs: int
    running_log_idle_seconds: int
    working_copy_idle_hours: int
    working_copy_max_size_gib: int


@dataclass(frozen=True)
class ViewerLimitsPolicy:
    max_closed_range_bytes: int
    max_fallback_bytes: int
    max_gene_table_bytes: int
    max_genes: int
    remote_head_timeout_seconds: int
    remote_max_grants: int


@dataclass(frozen=True)
class LimitsPolicy:
    artifacts: ArtifactsLimitsPolicy
    auth: AuthLimitsPolicy
    csp: CspLimitsPolicy
    http: HttpLimitsPolicy
    jobs: JobsLimitsPolicy
    library: LibraryLimitsPolicy
    mcp: McpLimitsPolicy
    person_photo: PersonPhotoLimitsPolicy
    quality_thresholds: QualityThresholdsPolicy
    queries: QueriesLimitsPolicy
    storage: StorageLimitsPolicy
    viewer: ViewerLimitsPolicy


@dataclass(frozen=True)
class CohortDisclosureFloor:
    min_allele_count: int | None
    min_carriers: int | None
    min_relatedness: float | None
    min_samples: int | None


@dataclass(frozen=True)
class RegionOverlay:
    clinical_lab_accreditation: str
    clinical_lab_example: str
    cohort_disclosure_floor: CohortDisclosureFloor | None
    region_code: PolicyRegionCode


@dataclass(frozen=True)
class LocaleBundle:
    locale: PolicyLocaleCode
    strings: Mapping[str, str]


@dataclass(frozen=True)
class ResolvedPolicy:
    clinical: ClinicalPolicy
    digest: str
    limits: LimitsPolicy
    licenses: LicensesPolicy
    locale: PolicyLocaleCode
    network_links: NetworkLinksPolicy
    privacy_redaction: PrivacyRedactionPolicy
    protection: ProtectionPolicy
    region: RegionOverlay
    resolved_disclaimers: Mapping[str, str]
    resolved_texts: Mapping[str, str]
    schema_version: int
