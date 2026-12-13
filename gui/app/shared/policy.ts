/**
 * Strict TypeScript policy schema types and deterministic resolver matching
 * policy/schemas/policy.1.schema.json, src/wgsextract_cli/policy/, and
 * daemon/internal/policy/.
 */

export const SUPPORTED_POLICY_REGIONS = ["default", "US", "EU", "GB"] as const;
export type PolicyRegionCode = (typeof SUPPORTED_POLICY_REGIONS)[number];

export const SUPPORTED_POLICY_LOCALES = ["en", "de", "fr", "pt-BR"] as const;
export type PolicyLocaleCode = (typeof SUPPORTED_POLICY_LOCALES)[number];

export type PolicyNetworkMode = "off" | "low" | "full";
export type PolicyDesktopConsentState = "pending" | "accepted" | "deferred";

export const EU_COUNTRY_CODES: ReadonlySet<string> = new Set([
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES",
    "FI", "FR", "GR", "HR", "HU", "IE", "IT", "LT", "LU",
    "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK",
]);

const LOCALE_EXACT: Readonly<Record<string, PolicyLocaleCode>> = {
    en: "en",
    de: "de",
    fr: "fr",
    "pt-br": "pt-BR",
};

const LOCALE_PRIMARY: Readonly<Record<string, PolicyLocaleCode>> = {
    en: "en",
    de: "de",
    fr: "fr",
    pt: "pt-BR",
};

export interface ConsentVersions {
    readonly dorado_license: number;
    readonly first_launch_network: number;
    readonly gene_iobio: number;
    readonly health_gate: number;
    readonly hirisplex_upload: number;
    readonly problem_report: number;
    readonly remote_viewer: number;
}

export interface DisclaimerRule {
    readonly opt_in_api_field: string;
    readonly opt_in_cli_flag: string;
    readonly requires_opt_in: boolean;
    readonly text_key: string;
}

export interface HealthGatePolicy {
    readonly acknowledge_text_key: string;
    readonly body_text_key: string;
    readonly consent_version: number;
    readonly gated_tasks: readonly string[];
    readonly once_text_key: string;
    readonly storage_key: string;
    readonly title_text_key: string;
    readonly ungated_advanced_tasks: readonly string[];
}

export interface ClinicalPolicy {
    readonly consent_versions: ConsentVersions;
    readonly disclaimers: Readonly<Record<string, DisclaimerRule>>;
    readonly health_gate: HealthGatePolicy;
}

export interface PgsCatalogPolicy {
    readonly attribution_license_regex: string;
    readonly catalog_origin: string;
    readonly curated_scores: Readonly<Record<string, string>>;
    readonly default_license: string;
    readonly weights_root: string;
}

export interface ResourceLicenseEntry {
    readonly attribution: string;
    readonly license: string;
    readonly license_url: string;
    readonly redistributable: boolean;
    readonly restrictions: string;
    readonly summary: string;
}

export interface CyriusLicensePolicy {
    readonly bundle_allowed: boolean;
    readonly license_name: string;
    readonly noncommercial_only: boolean;
    readonly note: string;
    readonly pinned_version: string;
}

export interface DoradoLicensePolicy {
    readonly consent_version: number;
    readonly name: string;
    readonly requires_acceptance: boolean;
    readonly terms: string;
    readonly url: string;
}

export interface GeneIobioLicensePolicy {
    readonly consent_version: number;
    readonly license_summary: string;
    readonly not_for_clinical_use: boolean;
    readonly vendor_contact: string;
}

export interface ParaphaseLicensePolicy {
    readonly bsd_license: string;
    readonly pacbio_license: string;
    readonly pacbio_required_platform_tag: string;
    readonly pinned_bsd_version: string;
}

export interface ToolLicensesPolicy {
    readonly cyrius: CyriusLicensePolicy;
    readonly dorado: DoradoLicensePolicy;
    readonly gene_iobio: GeneIobioLicensePolicy;
    readonly paraphase: ParaphaseLicensePolicy;
}

export interface LicensesPolicy {
    readonly pgs_catalog: PgsCatalogPolicy;
    readonly readiness_terms_notice_key: string;
    readonly resource_licenses: Readonly<Record<string, ResourceLicenseEntry>>;
    readonly tool_licenses: ToolLicensesPolicy;
}

export interface DocsLinksPolicy {
    readonly app_devdocs_base_url: string;
    readonly app_docs_base_url: string;
    readonly cli_docs_base_url: string;
    readonly diagnostic_doc: string;
    readonly documented_warnings: readonly string[];
    readonly site_base_url: string;
}

export interface ExternalToolsPolicy {
    readonly certification_base_url: string;
    readonly gene_iobio_builds: Readonly<Record<string, string>>;
    readonly gene_iobio_consent_version: number;
    readonly gene_iobio_url: string;
    readonly hirisplex_calculator_url: string;
    readonly hirisplex_disclosure_key: string;
    readonly project_repository_url: string;
}

export interface LineageLinkTemplate {
    readonly id: string;
    readonly label: string;
    readonly url_template: string;
}

export interface LineageLinksPolicy {
    readonly max_haplogroup_length: number;
    readonly mt_templates: readonly LineageLinkTemplate[];
    readonly tree_link_ids_mt: Readonly<Record<string, readonly string[]>>;
    readonly tree_link_ids_y: Readonly<Record<string, readonly string[]>>;
    readonly unknown_haplogroups: readonly string[];
    readonly y_templates: readonly LineageLinkTemplate[];
}

export interface NetworkModesPolicy {
    readonly default_cli_mode: PolicyNetworkMode;
    readonly default_desktop_consent: PolicyDesktopConsentState;
    readonly ordered_modes: readonly PolicyNetworkMode[];
    readonly pending_effective_mode: PolicyNetworkMode;
}

export interface TransportPolicy {
    readonly allow_host_wildcards: boolean;
    readonly allow_https_to_http_downgrade: boolean;
    readonly allow_remote_input_query_or_credentials: boolean;
    readonly allowed_http_schemes: readonly string[];
    readonly allowed_remote_input_suffixes: readonly string[];
}

export interface NetworkLinksPolicy {
    readonly docs: DocsLinksPolicy;
    readonly external_tools: ExternalToolsPolicy;
    readonly learn_doc_allowlist: readonly string[];
    readonly lineage_links: LineageLinksPolicy;
    readonly network_modes: NetworkModesPolicy;
    readonly transport: TransportPolicy;
}

export interface CohortDisclosurePolicy {
    readonly beacon_refuse_below_minimums: boolean;
    readonly beacon_warning_key: string;
    readonly min_allele_count: number;
    readonly min_carriers: number;
    readonly min_relatedness: number;
    readonly min_samples: number;
}

export interface DestructivePolicy {
    readonly conversion_required_code: string;
    readonly conversion_required_status: string;
    readonly conversion_requires_confirmed: boolean;
    readonly conversion_requires_idle_server: boolean;
    readonly default_allow_destructive: boolean;
    readonly default_allow_reference_removal: boolean;
    readonly default_allow_removals: boolean;
    readonly deletable_origin: string;
    readonly destructive_disabled_code: string;
    readonly forbid_destructive_one_click_rerun: boolean;
    readonly lab_file_protected_code: string;
    readonly lab_file_protected_text_key: string;
}

export interface FilesystemProtectionPolicy {
    readonly refuse_symlink_escape: boolean;
    readonly refuse_unc_network_paths: boolean;
}

export interface OnlineOnlyPolicy {
    readonly default_allow_online_only: boolean;
    readonly reference_unconfirmed_code: string;
    readonly refusal_code: string;
    readonly refusal_http_status: number;
    readonly require_sha256_digest_binding: boolean;
}

export interface YDnaSexGatePolicy {
    readonly block_code: string;
    readonly block_unless_forced_commands: readonly string[];
    readonly block_unless_forced_operations: readonly string[];
    readonly blocking_confidences: readonly string[];
    readonly extract_female_warning_code: string;
    readonly extract_skipped_warning_code: string;
    readonly forced_warning_code: string;
    readonly unknown_warning_code: string;
    readonly warn_only_commands: readonly string[];
    readonly warn_only_targets: readonly string[];
}

export interface ProtectionPolicy {
    readonly cohort_disclosure: CohortDisclosurePolicy;
    readonly destructive: DestructivePolicy;
    readonly filesystem: FilesystemProtectionPolicy;
    readonly online_only: OnlineOnlyPolicy;
    readonly y_dna_sex_gate: YDnaSexGatePolicy;
}

export interface ProblemReportPolicy {
    readonly allowed_url_host: string;
    readonly allowed_url_path_regex: string;
    readonly allowed_url_scheme: string;
    readonly default_log_lines: number;
    readonly description_field: string;
    readonly diagnostics_field: string;
    readonly draft_ttl_seconds: number;
    readonly issues_url: string;
    readonly labels: readonly string[];
    readonly max_drafts: number;
    readonly max_title_length: number;
    readonly max_url_length: number;
    readonly min_url_length: number;
    readonly min_username_length: number;
    readonly redact_home_dir: boolean;
    readonly redact_username: boolean;
    readonly require_network_activity: string;
    readonly shareable_metrics_regex: string;
    readonly template: string;
}

export interface RemoteSessionPolicy {
    readonly allowed_get_exact: readonly string[];
    readonly allowed_get_patterns: readonly string[];
    readonly allowed_head_patterns: readonly string[];
    readonly allowed_post_exact: readonly string[];
    readonly allowed_post_patterns: readonly string[];
    readonly redacted_headers: readonly string[];
    readonly redacted_job_fields: readonly string[];
    readonly redacted_settings_network_mode: PolicyNetworkMode;
    readonly strip_filesystem_paths_to_basename: boolean;
    readonly suppressed_code: string;
    readonly suppressed_text_key: string;
}

export interface PrivacyRedactionPolicy {
    readonly problem_report: ProblemReportPolicy;
    readonly remote_session: RemoteSessionPolicy;
}

export interface ArtifactsLimitsPolicy {
    readonly inline_content_types: Readonly<Record<string, string>>;
    readonly max_filename_chars: number;
    readonly max_inline_bytes: number;
    readonly system_openable_extra_extensions: readonly string[];
}

export interface AuthLimitsPolicy {
    readonly api_token_header: string;
    readonly credential_file_mode_octal: string;
    readonly file_navigation_cookie: string;
    readonly file_navigation_lifetime_seconds: number;
    readonly last_seen_persist_interval_seconds: number;
    readonly max_active_sessions: number;
    readonly max_attempts_per_ip: number;
    readonly max_global_attempts: number;
    readonly max_remote_password_length: number;
    readonly min_api_token_length: number;
    readonly min_remote_password_length: number;
    readonly rate_limit_window_seconds: number;
    readonly remote_session_cookie: string;
    readonly scrypt_key_len: number;
    readonly scrypt_ln: number;
    readonly scrypt_p: number;
    readonly scrypt_r: number;
    readonly scrypt_salt_len: number;
    readonly session_lifetime_seconds: number;
}

export interface CspLimitsPolicy {
    readonly app: string;
    readonly artifact_sandbox: string;
}

export interface HttpLimitsPolicy {
    readonly body_timeout_seconds: number;
    readonly error_drain_max_bytes: number;
    readonly error_drain_timeout_seconds: number;
    readonly header_timeout_max_seconds: number;
    readonly header_timeout_min_seconds: number;
    readonly header_timeout_seconds: number;
    readonly input_timeout_seconds: number;
    readonly login_body_read_timeout_seconds: number;
    readonly max_body_bytes: number;
    readonly max_concurrency: number;
    readonly max_connections_default: number;
    readonly max_connections_max: number;
    readonly upstream_response_header_timeout_seconds: number;
    readonly write_timeout_seconds: number;
}

export interface JobsLimitsPolicy {
    readonly classic_max_recent_actions: number;
    readonly classic_max_session_entries: number;
    readonly default_max_log_bytes: number;
    readonly history_max_bytes: number;
    readonly history_min_jobs: number;
    readonly log_preview_max_bytes: number;
    readonly log_preview_tail_lines: number;
    readonly max_concurrent_preflight: number;
    readonly max_finished_jobs: number;
    readonly max_history_remove_ids: number;
    readonly max_job_events: number;
    readonly max_job_id_length: number;
    readonly max_rerun_approvals: number;
    readonly max_rerun_plan_bytes: number;
    readonly max_wait_seconds: number;
    readonly preflight_timeout_seconds: number;
    readonly rerun_approval_lifetime_seconds: number;
    readonly server_max_downloads: number;
    readonly server_max_jobs: number;
    readonly sse_keepalive_seconds: number;
}

export interface LibraryLimitsPolicy {
    readonly max_browse_entries: number;
    readonly max_browse_path_depth: number;
    readonly max_browse_path_length: number;
    readonly max_catalog_bytes: number;
    readonly max_depth: number;
    readonly max_entries: number;
    readonly max_files: number;
    readonly max_registry_bytes: number;
    readonly max_registry_records: number;
    readonly max_remembered_paths: number;
    readonly max_workspace_bytes: number;
}

export interface McpLimitsPolicy {
    readonly input_timeout_seconds: number;
    readonly max_body_bytes: number;
    readonly max_concurrent_calls: number;
    readonly max_sessions: number;
    readonly max_wait_seconds: number;
    readonly session_ttl_seconds: number;
}

export interface PersonPhotoLimitsPolicy {
    readonly allowed_extensions: readonly string[];
    readonly allowed_media_types: readonly string[];
    readonly max_bytes: number;
    readonly sniff_bytes: number;
}

export interface QualityThresholdsPolicy {
    readonly ancestry_min_shown_fraction: number;
    readonly confidence_high_depth: number;
    readonly confidence_high_gq: number;
    readonly confidence_min_depth: number;
    readonly confidence_min_gq: number;
    readonly pgs_keep_ambiguous: boolean;
    readonly pgs_min_match: number;
    readonly qc_max_contamination: number;
    readonly qc_min_diploid_depth: number;
    readonly qc_min_haploid_depth: number;
    readonly roh_flag_min_markers: number;
    readonly roh_flag_min_quality: number;
    readonly roh_froh_min_bp: number;
    readonly roh_long_bp: number;
}

export interface QueriesLimitsPolicy {
    readonly default_rows: number;
    readonly max_json_bytes: number;
    readonly max_manifest_findings: number;
    readonly max_relatedness_table_bytes: number;
    readonly max_result_card_bytes: number;
    readonly max_result_document_bytes: number;
    readonly max_rows: number;
    readonly max_scan_rows: number;
    readonly max_scan_seconds: number;
    readonly max_sql_steps: number;
    readonly max_tsv_line_bytes: number;
}

export interface StorageLimitsPolicy {
    readonly download_attempts: number;
    readonly download_cache_ttl_seconds: number;
    readonly download_timeout_seconds: number;
    readonly remote_max_index_bytes: number;
    readonly run_log_kept_runs: number;
    readonly running_log_idle_seconds: number;
    readonly working_copy_idle_hours: number;
    readonly working_copy_max_size_gib: number;
}

export interface ViewerLimitsPolicy {
    readonly max_closed_range_bytes: number;
    readonly max_fallback_bytes: number;
    readonly max_gene_table_bytes: number;
    readonly max_genes: number;
    readonly remote_head_timeout_seconds: number;
    readonly remote_max_grants: number;
}

export interface LimitsPolicy {
    readonly artifacts: ArtifactsLimitsPolicy;
    readonly auth: AuthLimitsPolicy;
    readonly csp: CspLimitsPolicy;
    readonly http: HttpLimitsPolicy;
    readonly jobs: JobsLimitsPolicy;
    readonly library: LibraryLimitsPolicy;
    readonly mcp: McpLimitsPolicy;
    readonly person_photo: PersonPhotoLimitsPolicy;
    readonly quality_thresholds: QualityThresholdsPolicy;
    readonly queries: QueriesLimitsPolicy;
    readonly storage: StorageLimitsPolicy;
    readonly viewer: ViewerLimitsPolicy;
}

export interface CohortDisclosureFloor {
    readonly min_allele_count: number | null;
    readonly min_carriers: number | null;
    readonly min_relatedness: number | null;
    readonly min_samples: number | null;
}

export interface RegionOverlay {
    readonly clinical_lab_accreditation: string;
    readonly clinical_lab_example: string;
    readonly cohort_disclosure_floor: CohortDisclosureFloor | null;
    readonly region_code: PolicyRegionCode;
}

export interface LocaleBundle {
    readonly locale: PolicyLocaleCode;
    readonly strings: Readonly<Record<string, string>>;
}

export interface PolicyDefaultsBundle {
    readonly clinical: ClinicalPolicy;
    readonly licenses: LicensesPolicy;
    readonly network_links: NetworkLinksPolicy;
    readonly protection: ProtectionPolicy;
    readonly privacy_redaction: PrivacyRedactionPolicy;
    readonly limits: LimitsPolicy;
}

export interface PolicySources {
    readonly defaults: PolicyDefaultsBundle;
    readonly regions: Readonly<Record<PolicyRegionCode, RegionOverlay>>;
    readonly locales: Readonly<Record<PolicyLocaleCode, LocaleBundle>>;
}

export interface PolicyResolveOptions {
    readonly policyRegion?: string | undefined;
    readonly locale?: string | undefined;
    readonly osLocale?: string | undefined;
}

export interface ResolvedPolicyPayload {
    readonly clinical: ClinicalPolicy;
    readonly limits: LimitsPolicy;
    readonly licenses: LicensesPolicy;
    readonly locale: PolicyLocaleCode;
    readonly network_links: NetworkLinksPolicy;
    readonly privacy_redaction: PrivacyRedactionPolicy;
    readonly protection: ProtectionPolicy;
    readonly region: RegionOverlay;
    readonly resolved_disclaimers: Readonly<Record<string, string>>;
    readonly resolved_texts: Readonly<Record<string, string>>;
    readonly schema_version: number;
}

export interface ResolvedPolicy extends ResolvedPolicyPayload {
    readonly digest: string;
}

function stripLocaleModifiers(tag: string): string {
    let clean = tag.trim();
    const atIndex = clean.indexOf("@");
    if (atIndex >= 0) clean = clean.slice(0, atIndex);
    const dotIndex = clean.indexOf(".");
    if (dotIndex >= 0) clean = clean.slice(0, dotIndex);
    return clean.replaceAll("_", "-").replace(/^-+|-+$/g, "");
}

function isAsciiAlpha(value: string): boolean {
    return /^[A-Za-z]+$/.test(value);
}

function extractRegionSubtag(localeTag: string): string {
    const clean = stripLocaleModifiers(localeTag);
    const upper = clean.toUpperCase();
    if (!clean || upper === "C" || upper === "POSIX") return "";
    const parts = clean.split("-").filter((part) => part.length > 0);
    if (parts.length < 2) return "";
    let idx = 1;
    const maybeScript = parts[idx];
    if (maybeScript !== undefined && maybeScript.length === 4 && isAsciiAlpha(maybeScript)) {
        idx += 1;
    }
    const maybeRegion = parts[idx];
    if (maybeRegion !== undefined && maybeRegion.length === 2 && isAsciiAlpha(maybeRegion)) {
        return maybeRegion.toUpperCase();
    }
    return "";
}

function mapCountryToRegion(countryCode: string): PolicyRegionCode {
    const code = countryCode.trim().toUpperCase();
    if (code === "US") return "US";
    if (code === "GB" || code === "UK") return "GB";
    if (code === "EU" || EU_COUNTRY_CODES.has(code)) return "EU";
    return "default";
}

/**
 * Resolve policy region strictly offline from explicit override or OS locale tag.
 * Never performs network requests or GeoIP lookups.
 */
export function detectPolicyRegion(
    localeTag = "",
    policyRegionOverride?: string,
): PolicyRegionCode {
    const trimmed = policyRegionOverride?.trim() ?? "";
    if (trimmed.length > 0) {
        const upper = trimmed.toUpperCase();
        if (upper === "DEFAULT") return "default";
        if (upper === "US") return "US";
        if (upper === "GB" || upper === "UK") return "GB";
        if (upper === "EU" || EU_COUNTRY_CODES.has(upper)) return "EU";
        throw new Error(`Unsupported policy_region override: ${trimmed}`);
    }
    const country = extractRegionSubtag(localeTag);
    return country ? mapCountryToRegion(country) : "default";
}

/** Normalize a BCP-47 / POSIX locale tag to a supported policy locale. */
export function normalizePolicyLocale(localeTag = ""): PolicyLocaleCode {
    const clean = stripLocaleModifiers(localeTag).toLowerCase();
    if (!clean || clean === "c" || clean === "posix") return "en";
    const exact = LOCALE_EXACT[clean];
    if (exact !== undefined) return exact;
    const primary = clean.split("-")[0] ?? "";
    return LOCALE_PRIMARY[primary] ?? "en";
}

function applyRegionFloor(
    protection: ProtectionPolicy,
    region: RegionOverlay,
): ProtectionPolicy {
    const floor = region.cohort_disclosure_floor;
    if (floor === null) return protection;
    const cd = protection.cohort_disclosure;
    return {
        ...protection,
        cohort_disclosure: {
            ...cd,
            min_allele_count: Math.max(cd.min_allele_count, floor.min_allele_count ?? cd.min_allele_count),
            min_carriers: Math.max(cd.min_carriers, floor.min_carriers ?? cd.min_carriers),
            min_relatedness: Math.max(cd.min_relatedness, floor.min_relatedness ?? cd.min_relatedness),
            min_samples: Math.max(cd.min_samples, floor.min_samples ?? cd.min_samples),
        },
    };
}

function stripDocumentEnvelope<T extends object>(doc: T): T {
    const out: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(doc)) {
        if (key === "$schema" || key === "schema_version" || key === "kind") continue;
        out[key] = value;
    }
    return out as T;
}

/** Resolve policy deterministically using defaults -> regions -> locales. */
export function resolvePolicy(
    sources: PolicySources,
    options: PolicyResolveOptions = {},
): ResolvedPolicyPayload {
    const osLocale = options.osLocale ?? "";
    const regionCode = detectPolicyRegion(osLocale, options.policyRegion);
    const localeCode = normalizePolicyLocale(options.locale ?? osLocale);

    const clinical = stripDocumentEnvelope(sources.defaults.clinical);
    const licenses = stripDocumentEnvelope(sources.defaults.licenses);
    const networkLinks = stripDocumentEnvelope(sources.defaults.network_links);
    const privacyRedaction = stripDocumentEnvelope(sources.defaults.privacy_redaction);
    const limits = stripDocumentEnvelope(sources.defaults.limits);
    const region = stripDocumentEnvelope(sources.regions[regionCode]);

    const baseLocale = stripDocumentEnvelope(sources.locales.en);
    const mergedStrings: Record<string, string> = { ...baseLocale.strings };
    if (localeCode !== "en") {
        const targetLocale = stripDocumentEnvelope(sources.locales[localeCode]);
        Object.assign(mergedStrings, targetLocale.strings);
    }

    const suffixTemplate = mergedStrings["clinical.lab_example_suffix"] ?? "";
    const clinicalLabSuffix = region.clinical_lab_example
        ? suffixTemplate.replaceAll("{example}", region.clinical_lab_example)
        : "";

    const resolvedTexts: Record<string, string> = {};
    for (const key of Object.keys(mergedStrings).sort()) {
        const rawText = mergedStrings[key] ?? "";
        resolvedTexts[key] = rawText
            .replaceAll("{clinical_lab_suffix}", clinicalLabSuffix)
            .replaceAll("{clinical_lab_accreditation}", region.clinical_lab_accreditation);
    }

    const resolvedDisclaimers: Record<string, string> = {};
    for (const discId of Object.keys(clinical.disclaimers).sort()) {
        const rule = clinical.disclaimers[discId];
        if (rule === undefined) continue;
        const text = resolvedTexts[rule.text_key];
        if (text === undefined) {
            throw new Error(`Disclaimer ${discId} references missing locale key ${rule.text_key}`);
        }
        resolvedDisclaimers[discId] = text;
    }

    const protection = applyRegionFloor(stripDocumentEnvelope(sources.defaults.protection), region);

    return {
        clinical,
        limits,
        licenses,
        locale: localeCode,
        network_links: networkLinks,
        privacy_redaction: privacyRedaction,
        protection,
        region,
        resolved_disclaimers: resolvedDisclaimers,
        resolved_texts: resolvedTexts,
        schema_version: 1,
    };
}

function canonicalizeValue(value: unknown): unknown {
    if (Array.isArray(value)) {
        return value.map((item) => canonicalizeValue(item));
    }
    if (value !== null && typeof value === "object") {
        const record = value as Record<string, unknown>;
        const sorted: Record<string, unknown> = {};
        for (const key of Object.keys(record).sort()) {
            sorted[key] = canonicalizeValue(record[key]);
        }
        return sorted;
    }
    return value;
}

/** Serialize a resolved policy payload (excluding digest) to canonical UTF-8 JSON. */
export function canonicalPolicyJson(policy: ResolvedPolicyPayload): string {
    const payload: ResolvedPolicyPayload = {
        clinical: policy.clinical,
        limits: policy.limits,
        licenses: policy.licenses,
        locale: policy.locale,
        network_links: policy.network_links,
        privacy_redaction: policy.privacy_redaction,
        protection: policy.protection,
        region: policy.region,
        resolved_disclaimers: policy.resolved_disclaimers,
        resolved_texts: policy.resolved_texts,
        schema_version: policy.schema_version,
    };
    return JSON.stringify(canonicalizeValue(payload));
}

/** Compute the canonical lowercase hex SHA-256 digest matching Python and Go. */
export async function computePolicyDigest(policy: ResolvedPolicyPayload): Promise<string> {
    const encoded = new TextEncoder().encode(canonicalPolicyJson(policy));
    const hashBuffer = await globalThis.crypto.subtle.digest("SHA-256", encoded);
    return Array.from(new Uint8Array(hashBuffer), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Resolve a policy snapshot and attach its canonical SHA-256 digest. */
export async function resolvePolicyWithDigest(
    sources: PolicySources,
    options: PolicyResolveOptions = {},
): Promise<ResolvedPolicy> {
    const payload = resolvePolicy(sources, options);
    const digest = await computePolicyDigest(payload);
    return { ...payload, digest };
}
