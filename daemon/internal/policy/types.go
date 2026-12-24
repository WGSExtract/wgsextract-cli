// Package policy loads and resolves the canonical WGS Extract policy tree (policy/).
package policy

// RegionCode identifies a supported regional policy overlay.
type RegionCode string

const (
	RegionDefault RegionCode = "default"
	RegionUS      RegionCode = "US"
	RegionEU      RegionCode = "EU"
	RegionGB      RegionCode = "GB"
)

// LocaleCode identifies a supported policy locale bundle.
type LocaleCode string

const (
	LocaleEN   LocaleCode = "en"
	LocaleDE   LocaleCode = "de"
	LocaleFR   LocaleCode = "fr"
	LocalePtBR LocaleCode = "pt-BR"
)

// NetworkMode is one of the ordered outbound network modes.
type NetworkMode string

const (
	NetworkModeOff  NetworkMode = "off"
	NetworkModeLow  NetworkMode = "low"
	NetworkModeFull NetworkMode = "full"
)

// DesktopConsentState is the initial or current desktop network consent state.
type DesktopConsentState string

const (
	DesktopConsentPending  DesktopConsentState = "pending"
	DesktopConsentAccepted DesktopConsentState = "accepted"
	DesktopConsentDeferred DesktopConsentState = "deferred"
)

// UseType is the user's self-certified use category (personal, academic, or commercial).
type UseType string

const (
	UseTypePersonal   UseType = "personal"
	UseTypeAcademic   UseType = "academic"
	UseTypeCommercial UseType = "commercial"
)

// LicenseStatus indicates whether a resource's allowed_use grant is verified or unverified.
type LicenseStatus string

const (
	LicenseStatusVerified   LicenseStatus = "verified"
	LicenseStatusUnverified LicenseStatus = "unverified"
)

// CommercialStatus indicates verified commercial availability or restriction.
type CommercialStatus string

const (
	CommercialStatusAllowed    CommercialStatus = "allowed"
	CommercialStatusRestricted CommercialStatus = "restricted"
	CommercialStatusUnverified CommercialStatus = "unverified"
)

// UseDecision is the tri-state result of checking a resource/feature against a use_type.
type UseDecision string

const (
	UseDecisionAllowed    UseDecision = "allowed"
	UseDecisionDisallowed UseDecision = "disallowed"
	UseDecisionUnverified UseDecision = "unverified"
)

// NOTE: Every struct below declares its fields in strict alphabetical order of
// its json tags so encoding/json emits canonical key-sorted JSON with zero
// untyped map conversions.

// ConsentVersions holds the integer consent version for each versioned gate.
type ConsentVersions struct {
	DoradoLicense      int `json:"dorado_license"`
	FirstLaunchNetwork int `json:"first_launch_network"`
	GeneIobio          int `json:"gene_iobio"`
	HealthGate         int `json:"health_gate"`
	HirisplexUpload    int `json:"hirisplex_upload"`
	ProblemReport      int `json:"problem_report"`
	RemoteViewer       int `json:"remote_viewer"`
}

// DisclaimerRule maps a clinical disclaimer ID to its locale key and opt-in flags.
type DisclaimerRule struct {
	OptInAPIField string `json:"opt_in_api_field"`
	OptInCLIFlag  string `json:"opt_in_cli_flag"`
	RequiresOptIn bool   `json:"requires_opt_in"`
	TextKey       string `json:"text_key"`
}

// HealthGatePolicy configures GUI health-task gating and acknowledgement versioning.
type HealthGatePolicy struct {
	AcknowledgeTextKey   string   `json:"acknowledge_text_key"`
	BodyTextKey          string   `json:"body_text_key"`
	ConsentVersion       int      `json:"consent_version"`
	GatedTasks           []string `json:"gated_tasks"`
	OnceTextKey          string   `json:"once_text_key"`
	StorageKey           string   `json:"storage_key"`
	TitleTextKey         string   `json:"title_text_key"`
	UngatedAdvancedTasks []string `json:"ungated_advanced_tasks"`
}

// ClinicalPolicy is the canonical clinical-disclaimer and consent policy.
type ClinicalPolicy struct {
	ConsentVersions ConsentVersions           `json:"consent_versions"`
	Disclaimers     map[string]DisclaimerRule `json:"disclaimers"`
	HealthGate      HealthGatePolicy          `json:"health_gate"`
}

// UseTypesPolicy defines the default and ordered self-certified use_type values.
type UseTypesPolicy struct {
	DefaultUseType  UseType   `json:"default_use_type"`
	OrderedUseTypes []UseType `json:"ordered_use_types"`
}

// PgsRestrictedScoreEntry describes one PGS Catalog score with verified use-type restrictions.
type PgsRestrictedScoreEntry struct {
	AllowedUse []UseType `json:"allowed_use"`
	LicenseURL string    `json:"license_url"`
	Summary    string    `json:"summary"`
}

// PgsCatalogPolicy governs PGS Catalog licence checks and curated non-NC scores.
type PgsCatalogPolicy struct {
	AcademicOnlyLicenseRegex   string                             `json:"academic_only_license_regex"`
	AttributionLicenseRegex    string                             `json:"attribution_license_regex"`
	CatalogOrigin              string                             `json:"catalog_origin"`
	CuratedScores              map[string]string                  `json:"curated_scores"`
	DefaultLicense             string                             `json:"default_license"`
	NoncommercialLicenseRegex  string                             `json:"noncommercial_license_regex"`
	NoncommercialNegationRegex string                             `json:"noncommercial_negation_regex"`
	RestrictedScores           map[string]PgsRestrictedScoreEntry `json:"restricted_scores"`
	WeightsRoot                string                             `json:"weights_root"`
}

// ResourceLicenseEntry describes audited rights metadata for one reference resource.
type ResourceLicenseEntry struct {
	AllowedUse       []UseType        `json:"allowed_use"`
	Attribution      string           `json:"attribution"`
	CommercialStatus CommercialStatus `json:"commercial_status"`
	License          string           `json:"license"`
	LicenseURL       string           `json:"license_url"`
	Redistributable  bool             `json:"redistributable"`
	Restrictions     string           `json:"restrictions"`
	Summary          string           `json:"summary"`
	UseStatus        LicenseStatus    `json:"use_status"`
}

// CyriusLicensePolicy records Cyrius's PolyForm Strict non-bundling constraint.
type CyriusLicensePolicy struct {
	AllowedUse        []UseType `json:"allowed_use"`
	BundleAllowed     bool      `json:"bundle_allowed"`
	LicenseName       string    `json:"license_name"`
	LicenseURL        string    `json:"license_url"`
	NoncommercialOnly bool      `json:"noncommercial_only"`
	Note              string    `json:"note"`
	PinnedVersion     string    `json:"pinned_version"`
}

// DoradoLicensePolicy records Dorado's ONT Public License acceptance gate.
type DoradoLicensePolicy struct {
	AllowedUse         []UseType `json:"allowed_use"`
	ConsentVersion     int       `json:"consent_version"`
	Name               string    `json:"name"`
	RequiresAcceptance bool      `json:"requires_acceptance"`
	Terms              string    `json:"terms"`
	URL                string    `json:"url"`
}

// GeneIobioLicensePolicy records Frameshift Genomics terms for gene.iobio handoff.
type GeneIobioLicensePolicy struct {
	AllowedUse        []UseType `json:"allowed_use"`
	ConsentVersion    int       `json:"consent_version"`
	LicenseSummary    string    `json:"license_summary"`
	LicenseURL        string    `json:"license_url"`
	NotForClinicalUse bool      `json:"not_for_clinical_use"`
	VendorContact     string    `json:"vendor_contact"`
}

// ParaphaseLicensePolicy records Paraphase's dual BSD / PacBio licence constraints.
type ParaphaseLicensePolicy struct {
	AllowedUse                []UseType `json:"allowed_use"`
	BSDLicense                string    `json:"bsd_license"`
	LicenseURL                string    `json:"license_url"`
	PacBioLicense             string    `json:"pacbio_license"`
	PacBioRequiredPlatformTag string    `json:"pacbio_required_platform_tag"`
	PinnedBSDVersion          string    `json:"pinned_bsd_version"`
}

// ToolLicensesPolicy groups managed and external tool licence policies.
type ToolLicensesPolicy struct {
	Cyrius    CyriusLicensePolicy    `json:"cyrius"`
	Dorado    DoradoLicensePolicy    `json:"dorado"`
	GeneIobio GeneIobioLicensePolicy `json:"gene_iobio"`
	Paraphase ParaphaseLicensePolicy `json:"paraphase"`
}

// LicensesPolicy holds all tool licence gates, PGS rules, and resource rights summaries.
type LicensesPolicy struct {
	PgsCatalog              PgsCatalogPolicy                `json:"pgs_catalog"`
	ReadinessTermsNoticeKey string                          `json:"readiness_terms_notice_key"`
	ResourceLicenses        map[string]ResourceLicenseEntry `json:"resource_licenses"`
	ToolLicenses            ToolLicensesPolicy              `json:"tool_licenses"`
	UseTypes                UseTypesPolicy                  `json:"use_types"`
}

// DocsLinksPolicy holds canonical rendered documentation base URLs and warning codes.
type DocsLinksPolicy struct {
	AppDevdocsBaseURL  string   `json:"app_devdocs_base_url"`
	AppDocsBaseURL     string   `json:"app_docs_base_url"`
	CLIDocsBaseURL     string   `json:"cli_docs_base_url"`
	DiagnosticDoc      string   `json:"diagnostic_doc"`
	DocumentedWarnings []string `json:"documented_warnings"`
	SiteBaseURL        string   `json:"site_base_url"`
}

// ExternalToolsPolicy holds external calculator/viewer URLs and consent metadata.
type ExternalToolsPolicy struct {
	CertificationBaseURL    string            `json:"certification_base_url"`
	GeneIobioBuilds         map[string]string `json:"gene_iobio_builds"`
	GeneIobioConsentVersion int               `json:"gene_iobio_consent_version"`
	GeneIobioURL            string            `json:"gene_iobio_url"`
	HirisplexCalculatorURL  string            `json:"hirisplex_calculator_url"`
	HirisplexDisclosureKey  string            `json:"hirisplex_disclosure_key"`
	ProjectRepositoryURL    string            `json:"project_repository_url"`
}

// LineageLinkTemplate defines one public haplogroup tree link template.
type LineageLinkTemplate struct {
	ID          string `json:"id"`
	Label       string `json:"label"`
	URLTemplate string `json:"url_template"`
}

// LineageLinksPolicy holds haplogroup sanitization and public link templates.
type LineageLinksPolicy struct {
	MaxHaplogroupLength int                   `json:"max_haplogroup_length"`
	MtTemplates         []LineageLinkTemplate `json:"mt_templates"`
	TreeLinkIDsMt       map[string][]string   `json:"tree_link_ids_mt"`
	TreeLinkIDsY        map[string][]string   `json:"tree_link_ids_y"`
	UnknownHaplogroups  []string              `json:"unknown_haplogroups"`
	YTemplates          []LineageLinkTemplate `json:"y_templates"`
}

// NetworkModesPolicy defines mode ordering and offline-first defaults.
type NetworkModesPolicy struct {
	DefaultCLIMode        NetworkMode         `json:"default_cli_mode"`
	DefaultDesktopConsent DesktopConsentState `json:"default_desktop_consent"`
	OrderedModes          []NetworkMode       `json:"ordered_modes"`
	PendingEffectiveMode  NetworkMode         `json:"pending_effective_mode"`
}

// TransportPolicy defines outbound HTTP scheme, downgrade, and signed-URL rules.
type TransportPolicy struct {
	AllowHostWildcards                 bool     `json:"allow_host_wildcards"`
	AllowHTTPSToHTTPDowngrade          bool     `json:"allow_https_to_http_downgrade"`
	AllowRemoteInputQueryOrCredentials bool     `json:"allow_remote_input_query_or_credentials"`
	AllowedHTTPSchemes                 []string `json:"allowed_http_schemes"`
	AllowedRemoteInputSuffixes         []string `json:"allowed_remote_input_suffixes"`
}

// NetworkLinksPolicy holds outbound network policy and external URL allowlists.
type NetworkLinksPolicy struct {
	Docs              DocsLinksPolicy     `json:"docs"`
	ExternalTools     ExternalToolsPolicy `json:"external_tools"`
	LearnDocAllowlist []string            `json:"learn_doc_allowlist"`
	LineageLinks      LineageLinksPolicy  `json:"lineage_links"`
	NetworkModes      NetworkModesPolicy  `json:"network_modes"`
	Transport         TransportPolicy     `json:"transport"`
}

// CohortDisclosurePolicy holds privacy-suppression minimums for cohort exports.
type CohortDisclosurePolicy struct {
	BeaconRefuseBelowMinimums bool    `json:"beacon_refuse_below_minimums"`
	BeaconWarningKey          string  `json:"beacon_warning_key"`
	MinAlleleCount            int     `json:"min_allele_count"`
	MinCarriers               int     `json:"min_carriers"`
	MinRelatedness            float64 `json:"min_relatedness"`
	MinSamples                int     `json:"min_samples"`
}

// DestructivePolicy governs destructive removals, lab-original protection, and conversion guards.
type DestructivePolicy struct {
	ConversionRequiredCode         string `json:"conversion_required_code"`
	ConversionRequiredStatus       string `json:"conversion_required_status"`
	ConversionRequiresConfirmed    bool   `json:"conversion_requires_confirmed"`
	ConversionRequiresIdleServer   bool   `json:"conversion_requires_idle_server"`
	DefaultAllowDestructive        bool   `json:"default_allow_destructive"`
	DefaultAllowReferenceRemoval   bool   `json:"default_allow_reference_removal"`
	DefaultAllowRemovals           bool   `json:"default_allow_removals"`
	DeletableOrigin                string `json:"deletable_origin"`
	DestructiveDisabledCode        string `json:"destructive_disabled_code"`
	ForbidDestructiveOneClickRerun bool   `json:"forbid_destructive_one_click_rerun"`
	LabFileProtectedCode           string `json:"lab_file_protected_code"`
	LabFileProtectedTextKey        string `json:"lab_file_protected_text_key"`
}

// FilesystemProtectionPolicy governs UNC network-path and symlink-escape refusals.
type FilesystemProtectionPolicy struct {
	RefuseSymlinkEscape   bool `json:"refuse_symlink_escape"`
	RefuseUNCNetworkPaths bool `json:"refuse_unc_network_paths"`
}

// OnlineOnlyPolicy governs cloud-placeholder (dataless) read refusals.
type OnlineOnlyPolicy struct {
	DefaultAllowOnlineOnly     bool   `json:"default_allow_online_only"`
	ReferenceUnconfirmedCode   string `json:"reference_unconfirmed_code"`
	RefusalCode                string `json:"refusal_code"`
	RefusalHTTPStatus          int    `json:"refusal_http_status"`
	RequireSHA256DigestBinding bool   `json:"require_sha256_digest_binding"`
}

// YDnaSexGatePolicy preserves block_unless_forced (lineage y*) vs warn_only (extract y/ymt).
type YDnaSexGatePolicy struct {
	BlockCode                   string   `json:"block_code"`
	BlockUnlessForcedCommands   []string `json:"block_unless_forced_commands"`
	BlockUnlessForcedOperations []string `json:"block_unless_forced_operations"`
	BlockingConfidences         []string `json:"blocking_confidences"`
	ExtractFemaleWarningCode    string   `json:"extract_female_warning_code"`
	ExtractSkippedWarningCode   string   `json:"extract_skipped_warning_code"`
	ForcedWarningCode           string   `json:"forced_warning_code"`
	UnknownWarningCode          string   `json:"unknown_warning_code"`
	WarnOnlyCommands            []string `json:"warn_only_commands"`
	WarnOnlyTargets             []string `json:"warn_only_targets"`
}

// ProtectionPolicy holds destructive, origin, sex-gate, online-only, and cohort privacy rules.
type ProtectionPolicy struct {
	CohortDisclosure CohortDisclosurePolicy     `json:"cohort_disclosure"`
	Destructive      DestructivePolicy          `json:"destructive"`
	Filesystem       FilesystemProtectionPolicy `json:"filesystem"`
	OnlineOnly       OnlineOnlyPolicy           `json:"online_only"`
	YDnaSexGate      YDnaSexGatePolicy          `json:"y_dna_sex_gate"`
}

// ProblemReportPolicy defines GitHub bug-report redaction and URL allowlist rules.
type ProblemReportPolicy struct {
	AllowedURLHost         string   `json:"allowed_url_host"`
	AllowedURLPathRegex    string   `json:"allowed_url_path_regex"`
	AllowedURLScheme       string   `json:"allowed_url_scheme"`
	DefaultLogLines        int      `json:"default_log_lines"`
	DescriptionField       string   `json:"description_field"`
	DiagnosticsField       string   `json:"diagnostics_field"`
	DraftTTLSeconds        int      `json:"draft_ttl_seconds"`
	IssuesURL              string   `json:"issues_url"`
	Labels                 []string `json:"labels"`
	MaxDrafts              int      `json:"max_drafts"`
	MaxTitleLength         int      `json:"max_title_length"`
	MaxURLLength           int      `json:"max_url_length"`
	MinURLLength           int      `json:"min_url_length"`
	MinUsernameLength      int      `json:"min_username_length"`
	RedactHomeDir          bool     `json:"redact_home_dir"`
	RedactUsername         bool     `json:"redact_username"`
	RequireNetworkActivity string   `json:"require_network_activity"`
	ShareableMetricsRegex  string   `json:"shareable_metrics_regex"`
	Template               string   `json:"template"`
}

// RemoteSessionPolicy defines read-only remote route allowlists and redaction rules.
type RemoteSessionPolicy struct {
	AllowedGetExact                []string    `json:"allowed_get_exact"`
	AllowedGetPatterns             []string    `json:"allowed_get_patterns"`
	AllowedHeadPatterns            []string    `json:"allowed_head_patterns"`
	AllowedPostExact               []string    `json:"allowed_post_exact"`
	AllowedPostPatterns            []string    `json:"allowed_post_patterns"`
	RedactedHeaders                []string    `json:"redacted_headers"`
	RedactedJobFields              []string    `json:"redacted_job_fields"`
	RedactedSettingsNetworkMode    NetworkMode `json:"redacted_settings_network_mode"`
	StripFilesystemPathsToBasename bool        `json:"strip_filesystem_paths_to_basename"`
	SuppressedCode                 string      `json:"suppressed_code"`
	SuppressedTextKey              string      `json:"suppressed_text_key"`
}

// PrivacyRedactionPolicy holds problem-report and remote-session privacy redaction rules.
type PrivacyRedactionPolicy struct {
	ProblemReport ProblemReportPolicy `json:"problem_report"`
	RemoteSession RemoteSessionPolicy `json:"remote_session"`
}

// ArtifactsLimitsPolicy configures inline artifact preview types and filename caps.
type ArtifactsLimitsPolicy struct {
	InlineContentTypes            map[string]string `json:"inline_content_types"`
	MaxFilenameChars              int               `json:"max_filename_chars"`
	MaxInlineBytes                int64             `json:"max_inline_bytes"`
	SystemOpenableExtraExtensions []string          `json:"system_openable_extra_extensions"`
}

// AuthLimitsPolicy configures remote-access passwords, scrypt, rate limits, and cookies.
type AuthLimitsPolicy struct {
	APITokenHeader                 string `json:"api_token_header"`
	CredentialFileModeOctal        string `json:"credential_file_mode_octal"`
	FileNavigationCookie           string `json:"file_navigation_cookie"`
	FileNavigationLifetimeSeconds  int    `json:"file_navigation_lifetime_seconds"`
	LastSeenPersistIntervalSeconds int    `json:"last_seen_persist_interval_seconds"`
	MaxActiveSessions              int    `json:"max_active_sessions"`
	MaxAttemptsPerIP               int    `json:"max_attempts_per_ip"`
	MaxGlobalAttempts              int    `json:"max_global_attempts"`
	MaxRemotePasswordLength        int    `json:"max_remote_password_length"`
	MinAPITokenLength              int    `json:"min_api_token_length"`
	MinRemotePasswordLength        int    `json:"min_remote_password_length"`
	RateLimitWindowSeconds         int    `json:"rate_limit_window_seconds"`
	RemoteSessionCookie            string `json:"remote_session_cookie"`
	ScryptKeyLen                   int    `json:"scrypt_key_len"`
	ScryptLN                       int    `json:"scrypt_ln"`
	ScryptP                        int    `json:"scrypt_p"`
	ScryptR                        int    `json:"scrypt_r"`
	ScryptSaltLen                  int    `json:"scrypt_salt_len"`
	SessionLifetimeSeconds         int    `json:"session_lifetime_seconds"`
}

// CspLimitsPolicy holds the app and inline-artifact Content-Security-Policy headers.
type CspLimitsPolicy struct {
	App             string `json:"app"`
	ArtifactSandbox string `json:"artifact_sandbox"`
}

// HttpLimitsPolicy holds HTTP request body, timeout, and concurrency caps.
type HttpLimitsPolicy struct {
	BodyTimeoutSeconds                   int     `json:"body_timeout_seconds"`
	ErrorDrainMaxBytes                   int64   `json:"error_drain_max_bytes"`
	ErrorDrainTimeoutSeconds             int     `json:"error_drain_timeout_seconds"`
	HeaderTimeoutMaxSeconds              int     `json:"header_timeout_max_seconds"`
	HeaderTimeoutMinSeconds              float64 `json:"header_timeout_min_seconds"`
	HeaderTimeoutSeconds                 int     `json:"header_timeout_seconds"`
	InputTimeoutSeconds                  int     `json:"input_timeout_seconds"`
	LoginBodyReadTimeoutSeconds          int     `json:"login_body_read_timeout_seconds"`
	MaxBodyBytes                         int64   `json:"max_body_bytes"`
	MaxConcurrency                       int     `json:"max_concurrency"`
	MaxConnectionsDefault                int     `json:"max_connections_default"`
	MaxConnectionsMax                    int     `json:"max_connections_max"`
	UpstreamResponseHeaderTimeoutSeconds int     `json:"upstream_response_header_timeout_seconds"`
	WriteTimeoutSeconds                  int     `json:"write_timeout_seconds"`
}

// JobsLimitsPolicy holds job history, queue, SSE, preflight, and rerun caps.
type JobsLimitsPolicy struct {
	ClassicMaxRecentActions      int   `json:"classic_max_recent_actions"`
	ClassicMaxSessionEntries     int   `json:"classic_max_session_entries"`
	DefaultMaxLogBytes           int64 `json:"default_max_log_bytes"`
	HistoryMaxBytes              int64 `json:"history_max_bytes"`
	HistoryMinJobs               int   `json:"history_min_jobs"`
	LogPreviewMaxBytes           int64 `json:"log_preview_max_bytes"`
	LogPreviewTailLines          int   `json:"log_preview_tail_lines"`
	MaxConcurrentPreflight       int   `json:"max_concurrent_preflight"`
	MaxFinishedJobs              int   `json:"max_finished_jobs"`
	MaxHistoryRemoveIDs          int   `json:"max_history_remove_ids"`
	MaxJobEvents                 int   `json:"max_job_events"`
	MaxJobIDLength               int   `json:"max_job_id_length"`
	MaxRerunApprovals            int   `json:"max_rerun_approvals"`
	MaxRerunPlanBytes            int64 `json:"max_rerun_plan_bytes"`
	MaxWaitSeconds               int   `json:"max_wait_seconds"`
	PreflightTimeoutSeconds      int   `json:"preflight_timeout_seconds"`
	RerunApprovalLifetimeSeconds int   `json:"rerun_approval_lifetime_seconds"`
	ServerMaxDownloads           int   `json:"server_max_downloads"`
	ServerMaxJobs                int   `json:"server_max_jobs"`
	SSEKeepaliveSeconds          int   `json:"sse_keepalive_seconds"`
}

// LibraryLimitsPolicy holds library scanning, browsing, ownership, and registry caps.
type LibraryLimitsPolicy struct {
	MaxBrowseEntries        int   `json:"max_browse_entries"`
	MaxBrowsePathDepth      int   `json:"max_browse_path_depth"`
	MaxBrowsePathLength     int   `json:"max_browse_path_length"`
	MaxCatalogBytes         int64 `json:"max_catalog_bytes"`
	MaxDepth                int   `json:"max_depth"`
	MaxEntries              int   `json:"max_entries"`
	MaxFiles                int   `json:"max_files"`
	MaxOwnershipBytes       int64 `json:"max_ownership_bytes"`
	MaxOwnershipDepth       int   `json:"max_ownership_depth"`
	MaxOwnershipFolders     int   `json:"max_ownership_folders"`
	MaxRegistryBytes        int64 `json:"max_registry_bytes"`
	MaxRegistryRecords      int   `json:"max_registry_records"`
	MaxRememberedPaths      int   `json:"max_remembered_paths"`
	MaxWorkspaceBytes       int64 `json:"max_workspace_bytes"`
	OwnershipTimeoutSeconds int   `json:"ownership_timeout_seconds"`
}

// McpLimitsPolicy holds MCP HTTP and session limits.
type McpLimitsPolicy struct {
	InputTimeoutSeconds int   `json:"input_timeout_seconds"`
	MaxBodyBytes        int64 `json:"max_body_bytes"`
	MaxConcurrentCalls  int   `json:"max_concurrent_calls"`
	MaxSessions         int   `json:"max_sessions"`
	MaxWaitSeconds      int   `json:"max_wait_seconds"`
	SessionTTLSeconds   int   `json:"session_ttl_seconds"`
}

// PersonPhotoLimitsPolicy holds person avatar upload size and MIME allowlists.
type PersonPhotoLimitsPolicy struct {
	AllowedExtensions []string `json:"allowed_extensions"`
	AllowedMediaTypes []string `json:"allowed_media_types"`
	MaxBytes          int64    `json:"max_bytes"`
	SniffBytes        int      `json:"sniff_bytes"`
}

// QualityThresholdsPolicy holds QC, confidence, PGS, ancestry display, and ROH thresholds.
type QualityThresholdsPolicy struct {
	AncestryMinShownFraction float64 `json:"ancestry_min_shown_fraction"`
	ConfidenceHighDepth      int     `json:"confidence_high_depth"`
	ConfidenceHighGQ         int     `json:"confidence_high_gq"`
	ConfidenceMinDepth       int     `json:"confidence_min_depth"`
	ConfidenceMinGQ          int     `json:"confidence_min_gq"`
	PgsKeepAmbiguous         bool    `json:"pgs_keep_ambiguous"`
	PgsMinMatch              float64 `json:"pgs_min_match"`
	QcMaxContamination       float64 `json:"qc_max_contamination"`
	QcMinDiploidDepth        int     `json:"qc_min_diploid_depth"`
	QcMinHaploidDepth        int     `json:"qc_min_haploid_depth"`
	RohFlagMinMarkers        int     `json:"roh_flag_min_markers"`
	RohFlagMinQuality        int     `json:"roh_flag_min_quality"`
	RohFrohMinBp             int64   `json:"roh_froh_min_bp"`
	RohLongBp                int64   `json:"roh_long_bp"`
}

// QueriesLimitsPolicy holds variant, SQL, TSV, and result-document size caps.
type QueriesLimitsPolicy struct {
	DefaultRows              int   `json:"default_rows"`
	MaxJSONBytes             int64 `json:"max_json_bytes"`
	MaxManifestFindings      int   `json:"max_manifest_findings"`
	MaxRelatednessTableBytes int64 `json:"max_relatedness_table_bytes"`
	MaxResultCardBytes       int64 `json:"max_result_card_bytes"`
	MaxResultDocumentBytes   int64 `json:"max_result_document_bytes"`
	MaxRows                  int   `json:"max_rows"`
	MaxScanRows              int   `json:"max_scan_rows"`
	MaxScanSeconds           int   `json:"max_scan_seconds"`
	MaxSQLSteps              int   `json:"max_sql_steps"`
	MaxTSVLineBytes          int64 `json:"max_tsv_line_bytes"`
}

// StorageLimitsPolicy holds working-copy, run-log, download-cache, and remote-index caps.
type StorageLimitsPolicy struct {
	DownloadAttempts        int   `json:"download_attempts"`
	DownloadCacheTTLSeconds int   `json:"download_cache_ttl_seconds"`
	DownloadTimeoutSeconds  int   `json:"download_timeout_seconds"`
	RemoteMaxIndexBytes     int64 `json:"remote_max_index_bytes"`
	RunLogKeptRuns          int   `json:"run_log_kept_runs"`
	RunningLogIdleSeconds   int   `json:"running_log_idle_seconds"`
	WorkingCopyIdleHours    int   `json:"working_copy_idle_hours"`
	WorkingCopyMaxSizeGiB   int   `json:"working_copy_max_size_gib"`
}

// ViewerLimitsPolicy holds byte-range, remote-grant, and gene-table limits for IGV.
type ViewerLimitsPolicy struct {
	MaxClosedRangeBytes      int64 `json:"max_closed_range_bytes"`
	MaxFallbackBytes         int64 `json:"max_fallback_bytes"`
	MaxGeneTableBytes        int64 `json:"max_gene_table_bytes"`
	MaxGenes                 int   `json:"max_genes"`
	RemoteHeadTimeoutSeconds int   `json:"remote_head_timeout_seconds"`
	RemoteMaxGrants          int   `json:"remote_max_grants"`
}

// LimitsPolicy holds all cross-layer security, retention, and resource limits.
type LimitsPolicy struct {
	Artifacts         ArtifactsLimitsPolicy   `json:"artifacts"`
	Auth              AuthLimitsPolicy        `json:"auth"`
	CSP               CspLimitsPolicy         `json:"csp"`
	HTTP              HttpLimitsPolicy        `json:"http"`
	Jobs              JobsLimitsPolicy        `json:"jobs"`
	Library           LibraryLimitsPolicy     `json:"library"`
	MCP               McpLimitsPolicy         `json:"mcp"`
	PersonPhoto       PersonPhotoLimitsPolicy `json:"person_photo"`
	QualityThresholds QualityThresholdsPolicy `json:"quality_thresholds"`
	Queries           QueriesLimitsPolicy     `json:"queries"`
	Storage           StorageLimitsPolicy     `json:"storage"`
	Viewer            ViewerLimitsPolicy      `json:"viewer"`
}

// CohortDisclosureFloor optionally raises cohort disclosure minimums for a region.
type CohortDisclosureFloor struct {
	MinAlleleCount *int     `json:"min_allele_count"`
	MinCarriers    *int     `json:"min_carriers"`
	MinRelatedness *float64 `json:"min_relatedness"`
	MinSamples     *int     `json:"min_samples"`
}

// RegionOverlay captures region-specific clinical-laboratory phrasing and privacy floors.
type RegionOverlay struct {
	ClinicalLabAccreditation string                 `json:"clinical_lab_accreditation"`
	ClinicalLabExample       string                 `json:"clinical_lab_example"`
	CohortDisclosureFloor    *CohortDisclosureFloor `json:"cohort_disclosure_floor"`
	RegionCode               RegionCode             `json:"region_code"`
}

// LocaleBundle holds localized policy strings for one BCP-47 locale.
type LocaleBundle struct {
	Locale  LocaleCode        `json:"locale"`
	Strings map[string]string `json:"strings"`
}

// ResolvedPolicy is the deterministic (region, locale) policy snapshot with its SHA-256 digest.
type ResolvedPolicy struct {
	Clinical            ClinicalPolicy         `json:"clinical"`
	Digest              string                 `json:"digest"`
	Licenses            LicensesPolicy         `json:"licenses"`
	Limits              LimitsPolicy           `json:"limits"`
	Locale              LocaleCode             `json:"locale"`
	NetworkLinks        NetworkLinksPolicy     `json:"network_links"`
	PrivacyRedaction    PrivacyRedactionPolicy `json:"privacy_redaction"`
	Protection          ProtectionPolicy       `json:"protection"`
	Region              RegionOverlay          `json:"region"`
	ResolvedDisclaimers map[string]string      `json:"resolved_disclaimers"`
	ResolvedTexts       map[string]string      `json:"resolved_texts"`
	SchemaVersion       int                    `json:"schema_version"`
}

// Options controls region/locale resolution when loading policy/.
type Options struct {
	// PolicyRegion is an explicit operator/config override (e.g. "US", "EU", "GB", "default").
	PolicyRegion string
	// Locale is an explicit locale tag (e.g. "en", "de", "fr", "pt-BR").
	Locale string
	// OSLocale overrides OS locale detection when non-empty (primarily for deterministic tests).
	OSLocale string
}

// Internal document envelopes used to strictly decode policy/*.json files.
type documentHeader struct {
	Schema        string `json:"$schema"`
	SchemaVersion int    `json:"schema_version"`
	Kind          string `json:"kind"`
}

type clinicalDocument struct {
	documentHeader
	ClinicalPolicy
}

type licensesDocument struct {
	documentHeader
	LicensesPolicy
}

type networkLinksDocument struct {
	documentHeader
	NetworkLinksPolicy
}

type protectionDocument struct {
	documentHeader
	ProtectionPolicy
}

type privacyRedactionDocument struct {
	documentHeader
	PrivacyRedactionPolicy
}

type limitsDocument struct {
	documentHeader
	LimitsPolicy
}

type regionDocument struct {
	documentHeader
	RegionOverlay
}

type localeDocument struct {
	documentHeader
	LocaleBundle
}

// canonicalPolicyPayload matches ResolvedPolicy minus Digest, with fields in alphabetical order.
type canonicalPolicyPayload struct {
	Clinical            ClinicalPolicy         `json:"clinical"`
	Licenses            LicensesPolicy         `json:"licenses"`
	Limits              LimitsPolicy           `json:"limits"`
	Locale              LocaleCode             `json:"locale"`
	NetworkLinks        NetworkLinksPolicy     `json:"network_links"`
	PrivacyRedaction    PrivacyRedactionPolicy `json:"privacy_redaction"`
	Protection          ProtectionPolicy       `json:"protection"`
	Region              RegionOverlay          `json:"region"`
	ResolvedDisclaimers map[string]string      `json:"resolved_disclaimers"`
	ResolvedTexts       map[string]string      `json:"resolved_texts"`
	SchemaVersion       int                    `json:"schema_version"`
}
