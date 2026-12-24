/**
 * Strict TypeScript policy schema types and deterministic offline resolver matching
 * policy/schemas/policy.1.schema.json, src/wgsextract_cli/policy/, and
 * daemon/internal/policy/.
 */

import {
    BUNDLED_CLAIR3_RERIO_MODELS,
    BUNDLED_POLICY_SOURCES,
    BUNDLED_POLICY_V1_SCHEMA,
} from "./generated/policy-bundle.js";

export { BUNDLED_CLAIR3_RERIO_MODELS, BUNDLED_POLICY_SOURCES, BUNDLED_POLICY_V1_SCHEMA };

const CLAIR3_RERIO_MODEL_SET: ReadonlySet<string> = new Set(BUNDLED_CLAIR3_RERIO_MODELS);

export const SUPPORTED_POLICY_REGIONS = ["default", "US", "EU", "GB"] as const;
export type PolicyRegionCode = (typeof SUPPORTED_POLICY_REGIONS)[number];

export const SUPPORTED_POLICY_LOCALES = ["en", "de", "fr", "pt-BR"] as const;
export type PolicyLocaleCode = (typeof SUPPORTED_POLICY_LOCALES)[number];

export type PolicyNetworkMode = "off" | "low" | "full";
export type PolicyDesktopConsentState = "pending" | "accepted" | "deferred";
export type PolicyUseType = "personal" | "academic" | "commercial";
export type PolicyLicenseStatus = "verified" | "unverified";
export type PolicyCommercialStatus = "allowed" | "restricted" | "unverified";
export type PolicyUseDecision = "allowed" | "disallowed" | "unverified";

export const EU_COUNTRY_CODES: ReadonlySet<string> = new Set([
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES",
    "FI", "FR", "GR", "HR", "HU", "IE", "IT", "LT", "LU",
    "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK",
]);

const LOCALE_EXACT: ReadonlyMap<string, PolicyLocaleCode> = new Map([
    ["en", "en"],
    ["de", "de"],
    ["fr", "fr"],
    ["pt-br", "pt-BR"],
]);

const LOCALE_PRIMARY: ReadonlyMap<string, PolicyLocaleCode> = new Map([
    ["en", "en"],
    ["de", "de"],
    ["fr", "fr"],
    ["pt", "pt-BR"],
]);

// Validates well-formed BCP-47 / POSIX locale tags before stripping encoding (.)
// or modifier (@) suffixes so path syntax like "../../etc/passwd" is rejected fail-closed.
const VALID_LOCALE_TAG_RE =
    /^(?:[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})*|[Cc]|[Pp][Oo][Ss][Ii][Xx])(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)?(?:@[A-Za-z0-9][A-Za-z0-9_-]*)?$/;

const SUPPORTED_SCHEMA_KEYWORDS: ReadonlySet<string> = new Set([
    "$schema",
    "$id",
    "title",
    "description",
    "$defs",
    "$ref",
    "oneOf",
    "type",
    "const",
    "enum",
    "required",
    "properties",
    "additionalProperties",
    "minProperties",
    "items",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minLength",
    "pattern",
    "minimum",
    "maximum",
    "exclusiveMinimum",
]);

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

export interface UseTypesPolicy {
    readonly default_use_type: PolicyUseType;
    readonly ordered_use_types: readonly PolicyUseType[];
}

export interface PgsRestrictedScoreEntry {
    readonly allowed_use: readonly PolicyUseType[];
    readonly license_url: string;
    readonly summary: string;
}

export interface PgsCatalogPolicy {
    readonly academic_only_license_regex: string;
    readonly attribution_license_regex: string;
    readonly catalog_origin: string;
    readonly curated_scores: Readonly<Record<string, string>>;
    readonly default_license: string;
    readonly noncommercial_license_regex: string;
    readonly noncommercial_negation_regex: string;
    readonly restricted_scores: Readonly<Record<string, PgsRestrictedScoreEntry>>;
    readonly weights_root: string;
}

export interface ResourceLicenseEntry {
    readonly allowed_use: readonly PolicyUseType[];
    readonly attribution: string;
    readonly commercial_status: PolicyCommercialStatus;
    readonly license: string;
    readonly license_url: string;
    readonly redistributable: boolean;
    readonly restrictions: string;
    readonly summary: string;
    readonly use_status: PolicyLicenseStatus;
}

export interface CyriusLicensePolicy {
    readonly allowed_use: readonly PolicyUseType[];
    readonly bundle_allowed: boolean;
    readonly license_name: string;
    readonly license_url: string;
    readonly noncommercial_only: boolean;
    readonly note: string;
    readonly pinned_version: string;
}

export interface DoradoLicensePolicy {
    readonly allowed_use: readonly PolicyUseType[];
    readonly consent_version: number;
    readonly name: string;
    readonly requires_acceptance: boolean;
    readonly terms: string;
    readonly url: string;
}

export interface GeneIobioLicensePolicy {
    readonly allowed_use: readonly PolicyUseType[];
    readonly consent_version: number;
    readonly license_summary: string;
    readonly license_url: string;
    readonly not_for_clinical_use: boolean;
    readonly vendor_contact: string;
}

export interface ParaphaseLicensePolicy {
    readonly allowed_use: readonly PolicyUseType[];
    readonly bsd_license: string;
    readonly license_url: string;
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
    readonly use_types: UseTypesPolicy;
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
    readonly max_ownership_bytes: number;
    readonly max_ownership_depth: number;
    readonly max_ownership_folders: number;
    readonly max_registry_bytes: number;
    readonly max_registry_records: number;
    readonly max_remembered_paths: number;
    readonly max_workspace_bytes: number;
    readonly ownership_timeout_seconds: number;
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

export interface PolicyDocumentEnvelope {
    readonly $schema?: string | undefined;
    readonly schema_version: 1;
    readonly kind: string;
}

export type PolicyDocument<T> = T & PolicyDocumentEnvelope;

export interface PolicyDefaultsBundle {
    readonly clinical: PolicyDocument<ClinicalPolicy>;
    readonly licenses: PolicyDocument<LicensesPolicy>;
    readonly network_links: PolicyDocument<NetworkLinksPolicy>;
    readonly protection: PolicyDocument<ProtectionPolicy>;
    readonly privacy_redaction: PolicyDocument<PrivacyRedactionPolicy>;
    readonly limits: PolicyDocument<LimitsPolicy>;
}

export interface PolicySources {
    readonly defaults: PolicyDefaultsBundle;
    readonly regions: Readonly<Record<PolicyRegionCode, PolicyDocument<RegionOverlay>>>;
    readonly locales: Readonly<Record<PolicyLocaleCode, PolicyDocument<LocaleBundle>>>;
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

function isPlainRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
}

function getOwn<T>(obj: Readonly<Record<string, T>>, key: string): T | undefined {
    return Object.hasOwn(obj, key) ? obj[key] : undefined;
}

function validateLocaleTag(tag: string): string {
    const trimmed = tag.trim();
    if (trimmed.length === 0) return "";
    if (
        trimmed.includes("/") ||
        trimmed.includes("\\") ||
        trimmed.includes("\0") ||
        trimmed.includes("..") ||
        !VALID_LOCALE_TAG_RE.test(trimmed)
    ) {
        throw new Error(`Malformed locale tag: ${JSON.stringify(tag)}`);
    }
    return trimmed;
}

/**
 * Read the offline OS / runtime locale tag using consistent priority:
 * POSIX env (LC_ALL, LC_MESSAGES, LANG) when available, then browser/runtime
 * navigator.language / Intl locale. Never uses network requests or GeoIP.
 */
export function systemLocaleTag(): string {
    const procEnv = (globalThis as { process?: { env?: Readonly<Record<string, string | undefined>> } })
        .process?.env;
    if (procEnv !== undefined) {
        for (const key of ["LC_ALL", "LC_MESSAGES", "LANG"] as const) {
            const raw = getOwn(procEnv, key);
            if (typeof raw === "string" && raw.trim().length > 0) {
                try {
                    return validateLocaleTag(raw);
                } catch {
                    return "";
                }
            }
        }
    }
    const navLang = (globalThis as { navigator?: { language?: unknown } }).navigator?.language;
    if (typeof navLang === "string" && navLang.trim().length > 0) {
        try {
            return validateLocaleTag(navLang);
        } catch {
            // Fall through to Intl fallback.
        }
    }
    try {
        const intlLocale = new Intl.DateTimeFormat().resolvedOptions().locale;
        if (intlLocale && intlLocale.toLowerCase() !== "und") {
            return validateLocaleTag(intlLocale);
        }
    } catch {
        // Ignore unavailable Intl environments.
    }
    return "";
}

function stripLocaleModifiers(validTag: string): string {
    let clean = validTag;
    const atIndex = clean.indexOf("@");
    if (atIndex >= 0) clean = clean.slice(0, atIndex);
    const dotIndex = clean.indexOf(".");
    if (dotIndex >= 0) clean = clean.slice(0, dotIndex);
    return clean.replaceAll("_", "-").replace(/^-+|-+$/g, "");
}

function isAsciiAlpha(value: string): boolean {
    return /^[A-Za-z]+$/.test(value);
}

function extractRegionSubtag(validTag: string): string {
    const clean = stripLocaleModifiers(validTag);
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
 * Never performs network requests or GeoIP lookups. Rejects malformed locale tags
 * and unsupported overrides fail-closed.
 */
export function detectPolicyRegion(
    localeTag?: string,
    policyRegionOverride?: string,
): PolicyRegionCode {
    const validLocale = localeTag === undefined ? systemLocaleTag() : validateLocaleTag(localeTag);
    const trimmed = policyRegionOverride?.trim() ?? "";
    if (trimmed.length > 0) {
        const upper = trimmed.toUpperCase();
        if (upper === "DEFAULT") return "default";
        if (upper === "US") return "US";
        if (upper === "GB" || upper === "UK") return "GB";
        if (upper === "EU" || EU_COUNTRY_CODES.has(upper)) return "EU";
        throw new Error(`Unsupported policy_region override: ${trimmed}`);
    }
    const country = extractRegionSubtag(validLocale);
    return country ? mapCountryToRegion(country) : "default";
}

/**
 * Validate and normalize a BCP-47 / POSIX locale tag to a supported policy locale.
 * Rejects malformed tags and path syntax fail-closed; well-formed unsupported tags
 * fall back to English.
 */
export function normalizePolicyLocale(localeTag?: string): PolicyLocaleCode {
    const validLocale = localeTag === undefined ? systemLocaleTag() : validateLocaleTag(localeTag);
    const clean = stripLocaleModifiers(validLocale).toLowerCase();
    if (!clean || clean === "c" || clean === "posix") return "en";
    const exact = LOCALE_EXACT.get(clean);
    if (exact !== undefined) return exact;
    const primary = clean.split("-")[0] ?? "";
    return LOCALE_PRIMARY.get(primary) ?? "en";
}

const compiledSchemaPatterns = new Map<string, RegExp>();
let schemaKeywordsChecked = false;

function getCompiledPattern(pattern: string): RegExp {
    let re = compiledSchemaPatterns.get(pattern);
    if (re === undefined) {
        re = new RegExp(pattern);
        compiledSchemaPatterns.set(pattern, re);
    }
    return re;
}

function checkSchemaKeywords(node: Record<string, unknown>): void {
    for (const key of Object.keys(node)) {
        if (!SUPPORTED_SCHEMA_KEYWORDS.has(key)) {
            throw new Error(`Unsupported policy schema keyword: ${key}`);
        }
    }
    const defs = getOwn(node, "$defs");
    if (isPlainRecord(defs)) {
        for (const sub of Object.values(defs)) {
            if (isPlainRecord(sub)) checkSchemaKeywords(sub);
        }
    }
    const oneOf = getOwn(node, "oneOf");
    if (Array.isArray(oneOf)) {
        for (const sub of oneOf) {
            if (isPlainRecord(sub)) checkSchemaKeywords(sub);
        }
    }
    const props = getOwn(node, "properties");
    if (isPlainRecord(props)) {
        for (const sub of Object.values(props)) {
            if (isPlainRecord(sub)) checkSchemaKeywords(sub);
        }
    }
    const addl = getOwn(node, "additionalProperties");
    if (isPlainRecord(addl)) checkSchemaKeywords(addl);
    const items = getOwn(node, "items");
    if (isPlainRecord(items)) checkSchemaKeywords(items);
}

function jsonTypeOf(value: unknown): string {
    if (value === null) return "null";
    if (Array.isArray(value)) return "array";
    switch (typeof value) {
        case "boolean":
            return "boolean";
        case "string":
            return "string";
        case "number":
            if (!Number.isFinite(value)) {
                throw new Error(`Non-finite number ${String(value)} is not permitted`);
            }
            return Number.isInteger(value) ? "integer" : "number";
        case "object":
            return "object";
        default:
            throw new Error(`Unsupported JSON value type ${typeof value}`);
    }
}

function jsonEqual(a: unknown, b: unknown): boolean {
    if (typeof a === "boolean" || typeof b === "boolean") {
        return a === b;
    }
    if (typeof a === "number" && typeof b === "number") {
        return a === b;
    }
    if (a === null || b === null || typeof a !== typeof b) {
        return a === b;
    }
    if (Array.isArray(a) || Array.isArray(b)) {
        if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
        return a.every((item, idx) => jsonEqual(item, b[idx]));
    }
    if (isPlainRecord(a) && isPlainRecord(b)) {
        const keysA = Object.keys(a);
        const keysB = Object.keys(b);
        if (keysA.length !== keysB.length) return false;
        return keysA.every((key) => Object.hasOwn(b, key) && jsonEqual(a[key], b[key]));
    }
    return a === b;
}

function resolveSchemaRef(root: Record<string, unknown>, ref: string): Record<string, unknown> {
    const prefix = "#/$defs/";
    if (!ref.startsWith(prefix)) {
        throw new Error(`Unsupported schema $ref ${ref}`);
    }
    const name = ref.slice(prefix.length);
    const defs = getOwn(root, "$defs");
    if (!isPlainRecord(defs)) {
        throw new Error(`Missing schema $defs for ${ref}`);
    }
    const target = getOwn(defs, name);
    if (!isPlainRecord(target)) {
        throw new Error(`Missing schema definition ${name}`);
    }
    return target;
}

function validateSchemaNode(
    root: Record<string, unknown>,
    node: Record<string, unknown>,
    value: unknown,
    path: string,
): void {
    const ref = getOwn(node, "$ref");
    if (typeof ref === "string") {
        validateSchemaNode(root, resolveSchemaRef(root, ref), value, path);
    }

    const actualType = jsonTypeOf(value);

    const declaredType = getOwn(node, "type");
    if (declaredType !== undefined) {
        const allowed = typeof declaredType === "string"
            ? [declaredType]
            : (declaredType as readonly string[]);
        const matched =
            allowed.includes(actualType) || (actualType === "integer" && allowed.includes("number"));
        if (!matched) {
            throw new Error(`${path}: expected type ${JSON.stringify(allowed)}, got ${actualType}`);
        }
    }

    if (Object.hasOwn(node, "const")) {
        const expected = getOwn(node, "const");
        if (!jsonEqual(value, expected)) {
            throw new Error(`${path}: expected const ${JSON.stringify(expected)}, got ${JSON.stringify(value)}`);
        }
    }

    const enumValues = getOwn(node, "enum");
    if (Array.isArray(enumValues)) {
        if (!enumValues.some((candidate) => jsonEqual(value, candidate))) {
            throw new Error(`${path}: value ${JSON.stringify(value)} is not in allowed enum`);
        }
    }

    if (actualType === "string") {
        const text = value as string;
        const minLength = getOwn(node, "minLength");
        if (typeof minLength === "number" && Array.from(text).length < minLength) {
            throw new Error(`${path}: string length is below minimum ${minLength}`);
        }
        const pattern = getOwn(node, "pattern");
        if (typeof pattern === "string" && !getCompiledPattern(pattern).test(text)) {
            throw new Error(`${path}: string ${JSON.stringify(text)} does not match ${pattern}`);
        }
    } else if (actualType === "integer" || actualType === "number") {
        const num = value as number;
        const minimum = getOwn(node, "minimum");
        if (typeof minimum === "number" && num < minimum) {
            throw new Error(`${path}: value ${num} is below minimum ${minimum}`);
        }
        const maximum = getOwn(node, "maximum");
        if (typeof maximum === "number" && num > maximum) {
            throw new Error(`${path}: value ${num} exceeds maximum ${maximum}`);
        }
        const exclusiveMin = getOwn(node, "exclusiveMinimum");
        if (typeof exclusiveMin === "number" && num <= exclusiveMin) {
            throw new Error(`${path}: value ${num} must be > ${exclusiveMin}`);
        }
    } else if (actualType === "array") {
        const arr = value as readonly unknown[];
        const minItems = getOwn(node, "minItems");
        if (typeof minItems === "number" && arr.length < minItems) {
            throw new Error(`${path}: array length ${arr.length} is below minItems ${minItems}`);
        }
        const maxItems = getOwn(node, "maxItems");
        if (typeof maxItems === "number" && arr.length > maxItems) {
            throw new Error(`${path}: array length ${arr.length} exceeds maxItems ${maxItems}`);
        }
        if (getOwn(node, "uniqueItems") === true) {
            for (let i = 0; i < arr.length; i += 1) {
                for (let j = 0; j < i; j += 1) {
                    if (jsonEqual(arr[j], arr[i])) {
                        throw new Error(`${path}[${i}]: duplicate array item ${JSON.stringify(arr[i])}`);
                    }
                }
            }
        }
        const itemSchema = getOwn(node, "items");
        if (isPlainRecord(itemSchema)) {
            for (let i = 0; i < arr.length; i += 1) {
                validateSchemaNode(root, itemSchema, arr[i], `${path}[${i}]`);
            }
        }
    } else if (actualType === "object") {
        const obj = value as Record<string, unknown>;
        const keys = Object.keys(obj).sort();
        const minProps = getOwn(node, "minProperties");
        if (typeof minProps === "number" && keys.length < minProps) {
            throw new Error(`${path}: object has ${keys.length} properties, below minProperties ${minProps}`);
        }
        const required = getOwn(node, "required");
        if (Array.isArray(required)) {
            for (const reqKey of required as readonly string[]) {
                if (!Object.hasOwn(obj, reqKey)) {
                    throw new Error(`${path}: missing required property ${JSON.stringify(reqKey)}`);
                }
            }
        }
        const propsRaw = getOwn(node, "properties");
        const props = isPlainRecord(propsRaw) ? propsRaw : {};
        const addl = Object.hasOwn(node, "additionalProperties") ? node.additionalProperties : true;
        for (const key of keys) {
            const val = obj[key];
            const propPath = `${path}.${key}`;
            const propSchema = getOwn(props, key);
            if (isPlainRecord(propSchema)) {
                validateSchemaNode(root, propSchema, val, propPath);
            } else if (addl === false) {
                throw new Error(`${path}: unknown property ${JSON.stringify(key)}`);
            } else if (isPlainRecord(addl)) {
                validateSchemaNode(root, addl, val, propPath);
            }
        }
    }

    const oneOf = getOwn(node, "oneOf");
    if (Array.isArray(oneOf)) {
        let matches = 0;
        let firstError: Error | null = null;
        let matchedKindError: Error | null = null;
        const docKind = isPlainRecord(value) ? getOwn(value, "kind") : undefined;
        for (const branchRaw of oneOf) {
            if (!isPlainRecord(branchRaw)) continue;
            try {
                validateSchemaNode(root, branchRaw, value, path);
                matches += 1;
            } catch (err) {
                const errObj = err instanceof Error ? err : new Error(String(err));
                if (firstError === null) firstError = errObj;
                if (docKind !== undefined && matchedKindError === null) {
                    const branchRef = getOwn(branchRaw, "$ref");
                    const target = typeof branchRef === "string"
                        ? resolveSchemaRef(root, branchRef)
                        : branchRaw;
                    const targetProps = getOwn(target, "properties");
                    if (isPlainRecord(targetProps)) {
                        const kindProp = getOwn(targetProps, "kind");
                        if (isPlainRecord(kindProp) && jsonEqual(docKind, getOwn(kindProp, "const"))) {
                            matchedKindError = errObj;
                        }
                    }
                }
            }
        }
        if (matches !== 1) {
            if (matches === 0) {
                if (matchedKindError !== null) throw matchedKindError;
                if (firstError !== null) throw firstError;
            }
            throw new Error(`${path}: document matched ${matches} oneOf branches (expected 1)`);
        }
    }
}

function validatePolicyDocument<T>(
    doc: unknown,
    expectedKind: string,
    sourceLabel: string,
): T {
    if (!schemaKeywordsChecked) {
        checkSchemaKeywords(BUNDLED_POLICY_V1_SCHEMA as Record<string, unknown>);
        schemaKeywordsChecked = true;
    }
    if (!isPlainRecord(doc)) {
        throw new Error(`${sourceLabel}: policy document must be a JSON object`);
    }
    try {
        validateSchemaNode(
            BUNDLED_POLICY_V1_SCHEMA as Record<string, unknown>,
            BUNDLED_POLICY_V1_SCHEMA as Record<string, unknown>,
            doc,
            "$",
        );
    } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        throw new Error(`${sourceLabel}: ${message}`);
    }
    if (getOwn(doc, "schema_version") !== 1) {
        throw new Error(`${sourceLabel}: unsupported schema_version ${String(getOwn(doc, "schema_version"))}`);
    }
    if (getOwn(doc, "kind") !== expectedKind) {
        throw new Error(`${sourceLabel}: expected kind ${JSON.stringify(expectedKind)}, got ${JSON.stringify(getOwn(doc, "kind"))}`);
    }
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(doc)) {
        if (key === "$schema" || key === "schema_version" || key === "kind") continue;
        out[key] = doc[key];
    }
    return out as T;
}

function normalizeRegionOverlay(rawRegion: RegionOverlay): RegionOverlay {
    const rawFloor = rawRegion.cohort_disclosure_floor;
    const normalizedFloor: CohortDisclosureFloor | null = rawFloor === null
        ? null
        : {
            min_allele_count: rawFloor.min_allele_count ?? null,
            min_carriers: rawFloor.min_carriers ?? null,
            min_relatedness: rawFloor.min_relatedness ?? null,
            min_samples: rawFloor.min_samples ?? null,
        };
    return {
        clinical_lab_accreditation: rawRegion.clinical_lab_accreditation,
        clinical_lab_example: rawRegion.clinical_lab_example,
        cohort_disclosure_floor: normalizedFloor,
        region_code: rawRegion.region_code,
    };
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

function validateAllTextReferences(
    clinical: ClinicalPolicy,
    licenses: LicensesPolicy,
    networkLinks: NetworkLinksPolicy,
    privacyRedaction: PrivacyRedactionPolicy,
    protection: ProtectionPolicy,
    resolvedTexts: Readonly<Record<string, string>>,
): void {
    const refs: ReadonlyArray<readonly [string, string]> = [
        ["clinical.health_gate.acknowledge_text_key", clinical.health_gate.acknowledge_text_key],
        ["clinical.health_gate.body_text_key", clinical.health_gate.body_text_key],
        ["clinical.health_gate.once_text_key", clinical.health_gate.once_text_key],
        ["clinical.health_gate.title_text_key", clinical.health_gate.title_text_key],
        ["clinical.lab_example_suffix", "clinical.lab_example_suffix"],
        ["licenses.readiness_terms_notice_key", licenses.readiness_terms_notice_key],
        ["network_links.external_tools.hirisplex_disclosure_key", networkLinks.external_tools.hirisplex_disclosure_key],
        ["privacy_redaction.remote_session.suppressed_text_key", privacyRedaction.remote_session.suppressed_text_key],
        ["protection.cohort_disclosure.beacon_warning_key", protection.cohort_disclosure.beacon_warning_key],
        ["protection.destructive.lab_file_protected_text_key", protection.destructive.lab_file_protected_text_key],
    ];
    for (const [owner, key] of refs) {
        if (!Object.hasOwn(resolvedTexts, key)) {
            throw new Error(`${owner} references missing locale key ${key}`);
        }
    }
}

/** Resolve policy deterministically using defaults -> regions -> locales. */
export function resolvePolicy(
    sources: PolicySources,
    options: PolicyResolveOptions = {},
): ResolvedPolicyPayload {
    if (!isPlainRecord(sources) || !isPlainRecord(sources.defaults) || !isPlainRecord(sources.regions) || !isPlainRecord(sources.locales)) {
        throw new Error("PolicySources must provide defaults, regions, and locales objects");
    }
    const osLocale = options.osLocale === undefined ? systemLocaleTag() : validateLocaleTag(options.osLocale);
    const regionCode = detectPolicyRegion(osLocale, options.policyRegion);
    const localeCode = normalizePolicyLocale(options.locale === undefined ? osLocale : options.locale);

    const clinical = validatePolicyDocument<ClinicalPolicy>(
        getOwn(sources.defaults as unknown as Record<string, unknown>, "clinical"),
        "clinical",
        "defaults/clinical.json",
    );
    const licenses = validatePolicyDocument<LicensesPolicy>(
        getOwn(sources.defaults as unknown as Record<string, unknown>, "licenses"),
        "licenses",
        "defaults/licenses.json",
    );
    for (const [resId, entry] of Object.entries(licenses.resource_licenses)) {
        if (entry.use_status === "unverified") {
            if (entry.allowed_use.length > 0) {
                throw new Error(`Unverified resource license ${resId} must not declare allowed_use`);
            }
            if (entry.commercial_status === "allowed") {
                throw new Error(`Unverified resource license ${resId} cannot have commercial_status="allowed"`);
            }
        } else {
            if (entry.allowed_use.length === 0) {
                throw new Error(`Verified resource license ${resId} must declare non-empty allowed_use`);
            }
            const expectedCommercial: PolicyCommercialStatus = entry.allowed_use.includes("commercial")
                ? "allowed"
                : "restricted";
            if (entry.commercial_status !== expectedCommercial) {
                throw new Error(
                    `Resource license ${resId} commercial_status=${entry.commercial_status} contradicts allowed_use`,
                );
            }
        }
    }
    const networkLinks = validatePolicyDocument<NetworkLinksPolicy>(
        getOwn(sources.defaults as unknown as Record<string, unknown>, "network_links"),
        "network_links",
        "defaults/network_links.json",
    );
    const baseProtection = validatePolicyDocument<ProtectionPolicy>(
        getOwn(sources.defaults as unknown as Record<string, unknown>, "protection"),
        "protection",
        "defaults/protection.json",
    );
    const privacyRedaction = validatePolicyDocument<PrivacyRedactionPolicy>(
        getOwn(sources.defaults as unknown as Record<string, unknown>, "privacy_redaction"),
        "privacy_redaction",
        "defaults/privacy_redaction.json",
    );
    const limits = validatePolicyDocument<LimitsPolicy>(
        getOwn(sources.defaults as unknown as Record<string, unknown>, "limits"),
        "limits",
        "defaults/limits.json",
    );

    const rawRegionDoc = getOwn(sources.regions as unknown as Record<string, unknown>, regionCode);
    const region = normalizeRegionOverlay(
        validatePolicyDocument<RegionOverlay>(rawRegionDoc, "region", `regions/${regionCode}.json`),
    );
    if (region.region_code !== regionCode) {
        throw new Error(`regions/${regionCode}.json: region_code ${JSON.stringify(region.region_code)} does not match ${JSON.stringify(regionCode)}`);
    }

    const baseLocale = validatePolicyDocument<LocaleBundle>(
        getOwn(sources.locales as unknown as Record<string, unknown>, "en"),
        "locale",
        "locales/en.json",
    );
    if (baseLocale.locale !== "en") {
        throw new Error(`locales/en.json: locale ${JSON.stringify(baseLocale.locale)} does not match "en"`);
    }
    const mergedStrings: Record<string, string> = Object.create(null) as Record<string, string>;
    for (const key of Object.keys(baseLocale.strings)) {
        const value = getOwn(baseLocale.strings, key);
        if (value !== undefined) mergedStrings[key] = value;
    }
    if (localeCode !== "en") {
        const targetLocale = validatePolicyDocument<LocaleBundle>(
            getOwn(sources.locales as unknown as Record<string, unknown>, localeCode),
            "locale",
            `locales/${localeCode}.json`,
        );
        if (targetLocale.locale !== localeCode) {
            throw new Error(`locales/${localeCode}.json: locale ${JSON.stringify(targetLocale.locale)} does not match ${JSON.stringify(localeCode)}`);
        }
        for (const key of Object.keys(targetLocale.strings)) {
            const value = getOwn(targetLocale.strings, key);
            if (value !== undefined) mergedStrings[key] = value;
        }
    }

    if (!Object.hasOwn(mergedStrings, "clinical.lab_example_suffix")) {
        throw new Error("clinical.lab_example_suffix references missing locale key clinical.lab_example_suffix");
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
        const rule = getOwn(clinical.disclaimers, discId);
        if (rule === undefined) continue;
        const text = getOwn(resolvedTexts, rule.text_key);
        if (text === undefined) {
            throw new Error(`Disclaimer ${discId} references missing locale key ${rule.text_key}`);
        }
        resolvedDisclaimers[discId] = text;
    }

    const protection = applyRegionFloor(baseProtection, region);
    validateAllTextReferences(
        clinical,
        licenses,
        networkLinks,
        privacyRedaction,
        protection,
        resolvedTexts,
    );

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

let cachedDefaultPolicy: ResolvedPolicyPayload | undefined;
const cachedResolvedDefaults = new Map<string, ResolvedPolicyPayload>();

/** Resolve the bundled canonical policy offline without caller-supplied sources. */
export function resolveDefaultPolicy(
    options: PolicyResolveOptions = {},
): ResolvedPolicyPayload {
    return resolvePolicy(BUNDLED_POLICY_SOURCES, options);
}

/** Return the cached canonical default policy snapshot (region="default", locale="en"). */
export function defaultPolicy(): ResolvedPolicyPayload {
    cachedDefaultPolicy ??= resolveDefaultPolicy({
        osLocale: "en",
        policyRegion: "default",
        locale: "en",
    });
    return cachedDefaultPolicy;
}

function cachedDefaultPolicyFor(options: PolicyResolveOptions = {}): ResolvedPolicyPayload {
    if (
        options.osLocale === undefined &&
        options.policyRegion === undefined &&
        options.locale === undefined
    ) {
        return defaultPolicy();
    }
    const osLocale = options.osLocale === undefined ? systemLocaleTag() : validateLocaleTag(options.osLocale);
    const regionCode = detectPolicyRegion(osLocale, options.policyRegion);
    const localeCode = normalizePolicyLocale(options.locale === undefined ? osLocale : options.locale);
    const cacheKey = `${regionCode}:${localeCode}`;
    let resolved = cachedResolvedDefaults.get(cacheKey);
    if (resolved === undefined) {
        resolved = resolveDefaultPolicy({
            osLocale: "en",
            policyRegion: regionCode,
            locale: localeCode,
        });
        cachedResolvedDefaults.set(cacheKey, resolved);
    }
    return resolved;
}

function canonicalizeValue(value: unknown): unknown {
    if (typeof value === "number") {
        if (!Number.isFinite(value)) {
            throw new Error(`Non-finite number ${String(value)} cannot be canonicalized`);
        }
        return Object.is(value, -0) ? 0 : value;
    }
    if (Array.isArray(value)) {
        return value.map((item) => canonicalizeValue(item));
    }
    if (value !== null && typeof value === "object") {
        const record = value as Record<string, unknown>;
        const sorted: Record<string, unknown> = {};
        for (const key of Object.keys(record).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))) {
            sorted[key] = canonicalizeValue(record[key]);
        }
        return sorted;
    }
    return value;
}

/** Serialize a resolved policy payload (excluding digest) to RFC 8785 canonical UTF-8 JSON. */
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

/** Resolve the bundled canonical policy offline and attach its SHA-256 digest. */
export async function resolveDefaultPolicyWithDigest(
    options: PolicyResolveOptions = {},
): Promise<ResolvedPolicy> {
    return resolvePolicyWithDigest(BUNDLED_POLICY_SOURCES, options);
}

/** Return the canonical HealthGate policy section. */
export function healthGatePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): HealthGatePolicy {
    return policy.clinical.health_gate;
}

/** Return the required HealthGate consent_version from clinical policy. */
export function healthGateConsentVersion(policy: ResolvedPolicyPayload = defaultPolicy()): number {
    return policy.clinical.health_gate.consent_version;
}

/** Return the localStorage key used to persist HealthGate acknowledgement. */
export function healthGateStorageKey(policy: ResolvedPolicyPayload = defaultPolicy()): string {
    return policy.clinical.health_gate.storage_key;
}

/** Return true when taskId requires HealthGate acknowledgement in central policy. */
export function isHealthGatedTask(
    taskId: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    return policy.clinical.health_gate.gated_tasks.includes(taskId);
}

/** Return true when taskId is explicitly kept ungated in the advanced group. */
export function isUngatedAdvancedTask(
    taskId: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    return policy.clinical.health_gate.ungated_advanced_tasks.includes(taskId);
}

/**
 * Parse a persisted localStorage HealthGate value into an integer consent version.
 * Legacy unversioned `"true"` maps to version `1` so existing acknowledgements stay
 * valid for v1 while any consent_version bump (>= 2) re-prompts automatically.
 */
export function parseStoredHealthGateVersion(raw: string | null | undefined): number {
    if (raw === "true") return 1;
    if (typeof raw !== "string") return 0;
    const trimmed = raw.trim();
    if (!/^[1-9]\d*$/.test(trimmed)) return 0;
    const parsed = Number(trimmed);
    return Number.isSafeInteger(parsed) ? parsed : 0;
}

/** Normalize persisted desktop bundle-state HealthGate consent version (migrating legacy boolean true -> 1). */
export function normalizeHealthGateConsentVersion(
    version: unknown,
    legacyAcknowledged?: unknown,
): number {
    if (typeof version === "number" && Number.isSafeInteger(version) && version >= 0) {
        return version;
    }
    if (version === true || legacyAcknowledged === true) {
        return 1;
    }
    return 0;
}

/** Whether a stored HealthGate version (or legacy boolean) satisfies the required consent_version. */
export function isHealthGateAcknowledged(
    stored: number | boolean | null | undefined,
    requiredVersion: number = healthGateConsentVersion(),
): boolean {
    const version = normalizeHealthGateConsentVersion(stored);
    return version >= requiredVersion;
}

/** Resolve a clinical disclaimer through the offline (region, locale) policy cascade. */
export function clinicalDisclaimer(
    disclaimerId: string,
    options: PolicyResolveOptions = {},
): string {
    const resolved = cachedDefaultPolicyFor(options);
    const text = getOwn(resolved.resolved_disclaimers, disclaimerId);
    if (text === undefined) {
        throw new Error(`Unknown clinical disclaimer: ${disclaimerId}`);
    }
    return text;
}

export interface HealthGateResolvedTexts {
    readonly title: string;
    readonly body: string;
    readonly once: string;
    readonly acknowledge: string;
}

/** Resolve localized HealthGate copy from central policy locale bundles. */
export function healthGateTexts(options: PolicyResolveOptions = {}): HealthGateResolvedTexts {
    const resolved = cachedDefaultPolicyFor(options);
    const hg = resolved.clinical.health_gate;
    return {
        title: getOwn(resolved.resolved_texts, hg.title_text_key) ?? "",
        body: getOwn(resolved.resolved_texts, hg.body_text_key) ?? "",
        once: getOwn(resolved.resolved_texts, hg.once_text_key) ?? "",
        acknowledge: getOwn(resolved.resolved_texts, hg.acknowledge_text_key) ?? "",
    };
}

const RESOURCE_LICENSE_ALIASES: ReadonlyMap<string, string> = new Map([
    ["ancestry-ref", "ancestry"],
    ["benchmark-ont-hg002", "benchmark_ont_hg002"],
    ["clair3-models-rerio", "clair3_models_rerio"],
    ["gene-map", "gene_map"],
    ["gerp-hg19", "gerp_hg19"],
    ["gerp-hg38", "gerp_hg38"],
    ["gnomad-v2.1.1", "gnomad_v2"],
    ["gnomad-v4.1", "gnomad_v4"],
    ["haplogrep:mitotree-rcrs", "mitotree_rcrs"],
    ["microarray-targets", "microarray"],
    ["mitotree-rcrs", "mitotree_rcrs"],
    ["ucsc-liftover-chains", "ucsc_liftover_chains"],
    ["yleaf-theytree", "yleaf_theytree"],
    ["yleaf-ybrowse-positions", "yleaf_ybrowse_positions"],
    ["yleaf-yfull-tree", "yleaf_yfull_tree"],
    ["yleaf:theytree", "yleaf_theytree"],
    ["yleaf:yfull-positions", "yleaf_ybrowse_positions"],
    ["yleaf:yfull-tree", "yleaf_yfull_tree"],
]);

const TOOL_LICENSE_ALIASES: ReadonlyMap<string, "cyrius" | "dorado" | "gene_iobio" | "paraphase"> = new Map([
    ["cyrius", "cyrius"],
    ["tool:cyrius", "cyrius"],
    ["health cyp2d6", "cyrius"],
    ["dorado", "dorado"],
    ["tool:dorado", "dorado"],
    ["reads basecall", "dorado"],
    ["gene_iobio", "gene_iobio"],
    ["gene-iobio", "gene_iobio"],
    ["web:gene-iobio", "gene_iobio"],
    ["paraphase", "paraphase"],
    ["tool:paraphase", "paraphase"],
]);

export interface UseRestriction {
    readonly id: string;
    readonly allowed_use: readonly PolicyUseType[];
    readonly summary: string;
    readonly license_url: string;
    readonly use_status: PolicyLicenseStatus;
    readonly commercial_status: PolicyCommercialStatus;
}

const compiledPgsAttributionPatterns = new Map<string, RegExp>();

function getPgsAttributionPattern(pattern: string): RegExp {
    let re = compiledPgsAttributionPatterns.get(pattern);
    if (re === undefined) {
        re = new RegExp(`^(?:${pattern})$`);
        compiledPgsAttributionPatterns.set(pattern, re);
    }
    return re;
}

/** Return the canonical licenses policy section. */
export function licensesPolicy(policy: ResolvedPolicyPayload = defaultPolicy()): LicensesPolicy {
    return policy.licenses;
}

/** Return the canonical managed/external tool licence rules. */
export function toolLicensesPolicy(policy: ResolvedPolicyPayload = defaultPolicy()): ToolLicensesPolicy {
    return policy.licenses.tool_licenses;
}

/** Return Dorado's ONT Public License acceptance gate metadata. */
export function doradoLicensePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): DoradoLicensePolicy {
    return policy.licenses.tool_licenses.dorado;
}

/** Return Paraphase's dual BSD / PacBio licence constraints. */
export function paraphaseLicensePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): ParaphaseLicensePolicy {
    return policy.licenses.tool_licenses.paraphase;
}

/** Return Cyrius's PolyForm Strict non-bundling constraint. */
export function cyriusLicensePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): CyriusLicensePolicy {
    return policy.licenses.tool_licenses.cyrius;
}

/** Return Frameshift Genomics terms for the optional gene.iobio hand-off. */
export function geneIobioLicensePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): GeneIobioLicensePolicy {
    return policy.licenses.tool_licenses.gene_iobio;
}

/** Return PGS Catalog author-licence rules and curated non-NC score map. */
export function pgsCatalogPolicy(policy: ResolvedPolicyPayload = defaultPolicy()): PgsCatalogPolicy {
    return policy.licenses.pgs_catalog;
}

/** Whether a PGS Catalog score's licence imposes author terms beyond attribution. */
export function isPgsAuthorLicense(
    licenseText: string | null | undefined,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    const text = (licenseText ?? "").trim().replace(/\s+/g, " ");
    if (!text) return false;
    const catalog = policy.licenses.pgs_catalog;
    if (text.startsWith(catalog.default_license)) return false;
    const normalized = text.toLowerCase().replace(/\.+$/, "");
    return !getPgsAttributionPattern(catalog.attribution_license_regex).test(normalized);
}

/** Resolve a GUI/CLI dataset identifier to its canonical licenses.json key. */
export function canonicalResourceLicenseId(resourceId: string): string {
    const trimmed = resourceId.trim();
    return RESOURCE_LICENSE_ALIASES.get(trimmed) ?? trimmed;
}

/** Look up audited rights metadata for resourceId from licenses.json, or undefined if unknown. */
export function resourceLicense(
    resourceId: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): ResourceLicenseEntry | undefined {
    const canonical = canonicalResourceLicenseId(resourceId);
    return getOwn(policy.licenses.resource_licenses, canonical);
}

/** Look up audited rights metadata for resourceId from licenses.json, throwing if unknown. */
export function requireResourceLicense(
    resourceId: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): ResourceLicenseEntry {
    const entry = resourceLicense(resourceId, policy);
    if (entry === undefined) {
        throw new Error(`Unknown resource license: ${resourceId}`);
    }
    return entry;
}

/** Resolve the localized audited licence summary for resourceId from central policy. */
export function resourceLicenseSummary(
    resourceId: string,
    options: PolicyResolveOptions = {},
): string {
    const canonical = canonicalResourceLicenseId(resourceId);
    const resolved = cachedDefaultPolicyFor(options);
    const entry = getOwn(resolved.licenses.resource_licenses, canonical);
    if (entry === undefined) {
        throw new Error(`Unknown resource license: ${resourceId}`);
    }
    const localeKey = `licenses.resource.${canonical}.summary`;
    return getOwn(resolved.resolved_texts, localeKey) ?? entry.summary;
}

/** Resolve the localized readiness terms-redistribution notice from central policy. */
export function readinessTermsNotice(options: PolicyResolveOptions = {}): string {
    const resolved = cachedDefaultPolicyFor(options);
    return getOwn(resolved.resolved_texts, resolved.licenses.readiness_terms_notice_key) ?? "";
}

/** Return the canonical self-certified use_type defaults and choices. */
export function useTypesPolicy(policy: ResolvedPolicyPayload = defaultPolicy()): UseTypesPolicy {
    return policy.licenses.use_types;
}

/** Parse and normalize a use_type value against central policy; empty/undefined defaults to personal. */
export function parseUseType(
    raw: string | null | undefined,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): PolicyUseType | undefined {
    const ut = policy.licenses.use_types;
    if (raw === null || raw === undefined) return ut.default_use_type;
    const cleaned = raw.trim().toLowerCase();
    if (!cleaned) return ut.default_use_type;
    return ut.ordered_use_types.find((candidate) => candidate === cleaned);
}

/** Look up central use-type restriction for a resource, tool, or restricted PGS score. */
export function useRestriction(
    resourceOrFeatureId: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): UseRestriction | undefined {
    const raw = resourceOrFeatureId.trim();
    if (!raw) return undefined;
    const canonical = canonicalResourceLicenseId(raw);
    const resEntry = getOwn(policy.licenses.resource_licenses, canonical);
    if (resEntry !== undefined) {
        return {
            id: canonical,
            allowed_use: resEntry.allowed_use,
            summary: resEntry.summary,
            license_url: resEntry.license_url,
            use_status: resEntry.use_status,
            commercial_status: resEntry.commercial_status,
        };
    }
    const toolKey = TOOL_LICENSE_ALIASES.get(raw) ?? TOOL_LICENSE_ALIASES.get(raw.toLowerCase());
    if (toolKey !== undefined) {
        const tools = policy.licenses.tool_licenses;
        if (toolKey === "cyrius") {
            return {
                id: "cyrius",
                allowed_use: tools.cyrius.allowed_use,
                summary: tools.cyrius.note,
                license_url: tools.cyrius.license_url,
                use_status: "verified",
                commercial_status: tools.cyrius.allowed_use.includes("commercial") ? "allowed" : "restricted",
            };
        }
        if (toolKey === "dorado") {
            return {
                id: "dorado",
                allowed_use: tools.dorado.allowed_use,
                summary: `${tools.dorado.name}: ${tools.dorado.terms}.`,
                license_url: tools.dorado.url,
                use_status: "verified",
                commercial_status: tools.dorado.allowed_use.includes("commercial") ? "allowed" : "restricted",
            };
        }
        if (toolKey === "gene_iobio") {
            return {
                id: "gene_iobio",
                allowed_use: tools.gene_iobio.allowed_use,
                summary: tools.gene_iobio.license_summary,
                license_url: tools.gene_iobio.license_url,
                use_status: "verified",
                commercial_status: tools.gene_iobio.allowed_use.includes("commercial") ? "allowed" : "restricted",
            };
        }
        return {
            id: "paraphase",
            allowed_use: tools.paraphase.allowed_use,
            summary: `Paraphase v${tools.paraphase.pinned_bsd_version} (${tools.paraphase.bsd_license}).`,
            license_url: tools.paraphase.license_url,
            use_status: "verified",
            commercial_status: tools.paraphase.allowed_use.includes("commercial") ? "allowed" : "restricted",
        };
    }
    const pgsKey = raw.startsWith("pgs-score:") ? raw.slice("pgs-score:".length) : raw;
    const pgsEntry = getOwn(policy.licenses.pgs_catalog.restricted_scores, pgsKey);
    if (pgsEntry !== undefined) {
        return {
            id: pgsKey,
            allowed_use: pgsEntry.allowed_use,
            summary: pgsEntry.summary,
            license_url: pgsEntry.license_url,
            use_status: "verified",
            commercial_status: pgsEntry.allowed_use.includes("commercial") ? "allowed" : "restricted",
        };
    }
    return undefined;
}

/** Return the tri-state policy decision ("allowed", "disallowed", or "unverified"). */
export function usePolicyDecision(
    resourceOrFeatureId: string,
    useType: string | null | undefined = undefined,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): PolicyUseDecision {
    const restriction = useRestriction(resourceOrFeatureId, policy);
    if (restriction === undefined) {
        throw new Error(`Unknown resource or feature license: ${resourceOrFeatureId}`);
    }
    const active = parseUseType(useType, policy);
    if (active === undefined) {
        throw new Error(`Invalid use_type: ${String(useType)}`);
    }
    if (restriction.use_status === "verified") {
        return restriction.allowed_use.includes(active) ? "allowed" : "disallowed";
    }
    if (active === "commercial" && restriction.commercial_status === "restricted") {
        return "disallowed";
    }
    return "unverified";
}

/**
 * Resolve a pinned Clair3 model name or local model directory path (`NAME|DIR`)
 * to its central policy ID if its final path component is a Rerio-derived model.
 */
export function clair3ModelPolicyId(modelName: string | null | undefined): string | undefined {
    const raw = (modelName ?? "").trim();
    if (!raw) return undefined;
    const unprefixed = raw.startsWith("clair3:") ? raw.slice("clair3:".length).trim() : raw;
    const stripped = unprefixed.replace(/[/\\]+$/, "");
    if (!stripped) return undefined;
    const base = stripped.split(/[/\\]/).pop() ?? "";
    if (CLAIR3_RERIO_MODEL_SET.has(base)) {
        return "clair3_models_rerio";
    }
    return undefined;
}

/** Resolve the localized licence summary for any central-policy resource, tool, or PGS restriction. */
export function useRestrictionSummary(
    resourceOrFeatureId: string,
    options: PolicyResolveOptions = {},
): string {
    const resolved = cachedDefaultPolicyFor(options);
    const restriction = useRestriction(resourceOrFeatureId, resolved);
    if (restriction === undefined) {
        throw new Error(`Unknown resource or feature license: ${resourceOrFeatureId}`);
    }
    if (getOwn(resolved.licenses.resource_licenses, restriction.id) !== undefined) {
        return getOwn(resolved.resolved_texts, `licenses.resource.${restriction.id}.summary`) ?? restriction.summary;
    }
    const toolLocaleKey = `licenses.tool.${restriction.id}.summary`;
    const toolText = getOwn(resolved.resolved_texts, toolLocaleKey);
    if (toolText !== undefined) return toolText;
    const pgsLocaleKey = `licenses.pgs.${restriction.id}.summary`;
    const pgsText = getOwn(resolved.resolved_texts, pgsLocaleKey);
    if (pgsText !== undefined) return pgsText;
    return restriction.summary;
}

/** Return true when `value` is an exact licence terms URL listed in central policy. */
export function licenseTermsUrl(
    value: unknown,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): URL | undefined {
    if (typeof value !== "string" || !value.trim()) return undefined;
    const allowed = new Set<string>();
    for (const entry of Object.values(policy.licenses.resource_licenses)) {
        if (entry.license_url) allowed.add(entry.license_url);
    }
    const tools = policy.licenses.tool_licenses;
    if (tools.cyrius.license_url) allowed.add(tools.cyrius.license_url);
    if (tools.dorado.url) allowed.add(tools.dorado.url);
    if (tools.gene_iobio.license_url) allowed.add(tools.gene_iobio.license_url);
    if (tools.paraphase.license_url) allowed.add(tools.paraphase.license_url);
    for (const entry of Object.values(policy.licenses.pgs_catalog.restricted_scores)) {
        if (entry.license_url) allowed.add(entry.license_url);
    }
    if (!allowed.has(value)) return undefined;
    try {
        const parsed = new URL(value);
        if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return undefined;
        return parsed;
    } catch {
        return undefined;
    }
}

/** Return true ONLY when useType has a verified grant for resourceOrFeatureId. */
export function isUseAllowed(
    resourceOrFeatureId: string,
    useType: string | null | undefined = undefined,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    return usePolicyDecision(resourceOrFeatureId, useType, policy) === "allowed";
}

export type YDnaSexGateMode = "block_unless_forced" | "warn_only" | "none";

export interface EffectiveCohortMinimums {
    readonly min_samples: number;
    readonly min_allele_count: number;
    readonly min_carriers: number;
    readonly min_relatedness: number;
}

/** Return the canonical default protection policy section. */
export function protectionPolicy(policy: ResolvedPolicyPayload = defaultPolicy()): ProtectionPolicy {
    return policy.protection;
}

/** Return the canonical destructive-action and lab-original protection rules. */
export function destructivePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): DestructivePolicy {
    return policy.protection.destructive;
}

/** Return the canonical online-only cloud-placeholder refusal rules. */
export function onlineOnlyPolicy(policy: ResolvedPolicyPayload = defaultPolicy()): OnlineOnlyPolicy {
    return policy.protection.online_only;
}

/** Return the canonical filesystem containment rules (UNC/symlink refusal). */
export function filesystemProtectionPolicy(
    policy: ResolvedPolicyPayload = defaultPolicy(),
): FilesystemProtectionPolicy {
    return policy.protection.filesystem;
}

/** Return the canonical Y-DNA sex-gate rules (block_unless_forced vs warn_only). */
export function yDnaSexGatePolicy(policy: ResolvedPolicyPayload = defaultPolicy()): YDnaSexGatePolicy {
    return policy.protection.y_dna_sex_gate;
}

/** Whether a library file's origin is eligible for confirmed output removal. */
export function isDeletableOrigin(
    origin: string | null | undefined,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    return origin === policy.protection.destructive.deletable_origin;
}

/** Return the canonical error code refusing deletion of lab/original files. */
export function labFileProtectedCode(policy: ResolvedPolicyPayload = defaultPolicy()): string {
    return policy.protection.destructive.lab_file_protected_code;
}

/** Resolve the localized lab-original protection notice from central policy. */
export function labFileProtectedText(options: PolicyResolveOptions = {}): string {
    const resolved = cachedDefaultPolicyFor(options);
    return getOwn(resolved.resolved_texts, resolved.protection.destructive.lab_file_protected_text_key) ?? "";
}

/** Return the canonical error code refusing destructive actions when disabled. */
export function destructiveDisabledCode(policy: ResolvedPolicyPayload = defaultPolicy()): string {
    return policy.protection.destructive.destructive_disabled_code;
}

/** Return the canonical error code refusing source removal without conversion evidence. */
export function conversionRequiredCode(policy: ResolvedPolicyPayload = defaultPolicy()): string {
    return policy.protection.destructive.conversion_required_code;
}

/** Return the required lossless verification status before source removal. */
export function conversionRequiredStatus(policy: ResolvedPolicyPayload = defaultPolicy()): string {
    return policy.protection.destructive.conversion_required_status;
}

/** Whether CLI command uses block-unless-forced Y-DNA sex gating. */
export function isYLineageCommand(
    command: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    return policy.protection.y_dna_sex_gate.block_unless_forced_commands.includes(command.trim());
}

/** Whether API operation uses block-unless-forced Y-DNA sex gating. */
export function isYLineageOperation(
    op: string,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    return policy.protection.y_dna_sex_gate.block_unless_forced_operations.includes(op.trim());
}

/** Whether sex evidence with (confidence, declared) is strong enough to gate Y-DNA. */
export function isYSexBlockingConfidence(
    confidence: string | undefined,
    declared = false,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): boolean {
    const blocking = policy.protection.y_dna_sex_gate.blocking_confidences;
    if (declared && blocking.includes("declared")) return true;
    return typeof confidence === "string" && blocking.includes(confidence.trim());
}

/**
 * Classify a CLI command into its owner-approved Y-DNA sex-gate mode.
 * Owner-approved call #7 preserves the asymmetry between block_unless_forced
 * (`lineage y*`) and warn_only (`extract` targeting `y`/`ymt`).
 */
export function yDnaGateModeForCommand(
    command: string,
    target?: string | null,
    policy: ResolvedPolicyPayload = defaultPolicy(),
): YDnaSexGateMode {
    const gate = policy.protection.y_dna_sex_gate;
    const normalized = command.trim();
    if (gate.block_unless_forced_commands.includes(normalized)) {
        return "block_unless_forced";
    }
    if (gate.warn_only_commands.includes(normalized)) {
        if (target === undefined || target === null || gate.warn_only_targets.includes(target.trim().toLowerCase())) {
            return "warn_only";
        }
    }
    return "none";
}

/** Return the resolved cohort disclosure policy including any regional floor. */
export function cohortDisclosurePolicy(options: PolicyResolveOptions = {}): CohortDisclosurePolicy {
    return cachedDefaultPolicyFor(options).protection.cohort_disclosure;
}

/**
 * Resolve effective cohort disclosure minimums with optional stricter regional floors.
 * Owner-approved call #8 keeps `21 / 10 / 10 / 0.09` as global defaults while clamping
 * explicit overrides up to any non-null regional floor in `policy/regions/*.json`.
 */
export function effectiveCohortMinimums(
    requested: Partial<EffectiveCohortMinimums> = {},
    policy: ResolvedPolicyPayload = defaultPolicy(),
): EffectiveCohortMinimums {
    const defaults = policy.protection.cohort_disclosure;
    const floor = policy.region.cohort_disclosure_floor;
    let minSamples = requested.min_samples ?? defaults.min_samples;
    let minAlleleCount = requested.min_allele_count ?? defaults.min_allele_count;
    let minCarriers = requested.min_carriers ?? defaults.min_carriers;
    let minRelatedness = requested.min_relatedness ?? defaults.min_relatedness;
    if (floor !== null) {
        if (floor.min_samples !== null) minSamples = Math.max(minSamples, floor.min_samples);
        if (floor.min_allele_count !== null) minAlleleCount = Math.max(minAlleleCount, floor.min_allele_count);
        if (floor.min_carriers !== null) minCarriers = Math.max(minCarriers, floor.min_carriers);
        if (floor.min_relatedness !== null) minRelatedness = Math.max(minRelatedness, floor.min_relatedness);
    }
    return {
        min_samples: minSamples,
        min_allele_count: minAlleleCount,
        min_carriers: minCarriers,
        min_relatedness: minRelatedness,
    };
}

/** Resolve the localized Beacon aggregate sensitivity warning from central policy. */
export function beaconSensitiveWarning(options: PolicyResolveOptions = {}): string {
    const resolved = cachedDefaultPolicyFor(options);
    return getOwn(resolved.resolved_texts, resolved.protection.cohort_disclosure.beacon_warning_key) ?? "";
}
