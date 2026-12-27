package jobs

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf16"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

const (
	// PlanHelperModule is the Python module invoked by PythonPreflightEvaluator.
	PlanHelperModule = "wgsextract_cli.server.plan_helper"
	// UnconfirmedReferencePrefix matches UNCONFIRMED_REFERENCE in online_only_approval.py.
	UnconfirmedReferencePrefix = "reference-unconfirmed:"
	// DefaultPreflightTimeout bounds a single Python preflight delegation call.
	DefaultPreflightTimeout = 30 * time.Second
	// DefaultMaxConcurrentPreflight bounds simultaneous preflight/catalog/estimate/lookup evaluations.
	DefaultMaxConcurrentPreflight = 8
	maxPreflightStdoutBytes       = 16 << 20  // 16 MiB
	maxLibraryImportStdoutBytes   = 128 << 20 // 128 MiB (up to 50,000 imported paths)
	defaultLibraryImportTimeout   = 5 * time.Minute
	maxPreflightStderrBytes       = 64 << 10 // 64 KiB
)

// ArtifactIdentity pins a saved-artifact lookup to the exact file identity verified
// against a job receipt before delegating format reading to Python.
type ArtifactIdentity struct {
	Dev     uint64      `json:"dev"`
	Ino     json.Number `json:"ino"` // exact st_ino, up to 128 bits on ReFS
	Size    int64       `json:"size"`
	MtimeNs int64       `json:"mtime_ns"`
}

// PreflightContext carries authorization and path-scope settings for preflight and catalog queries.
// Allowed preserves nil (unrestricted) vs non-nil empty []string{} (deny all) across JSON encoding.
type PreflightContext struct {
	Allowed               []string          `json:"allowed"`
	AllowDestructive      bool              `json:"allow_destructive"`
	AllowReferenceRemoval bool              `json:"allow_reference_removal"`
	ConfigPath            string            `json:"config_path,omitempty"`
	WorkspaceDir          string            `json:"workspace_dir,omitempty"`
	DefaultOutdir         string            `json:"default_outdir,omitempty"`
	CatalogRoot           string            `json:"catalog_root,omitempty"`
	JobsDir               string            `json:"jobs_dir,omitempty"`
	Network               string            `json:"network,omitempty"`
	AllowLargeDownload    bool              `json:"allow_large_download,omitempty"`
	WorkingCopyOverrides  map[string]any    `json:"working_copy_overrides,omitempty"`
	Local                 bool              `json:"local,omitempty"`
	ExpectedIdentity      *ArtifactIdentity `json:"expected_identity,omitempty"`
	VariantVerdictsPath   string            `json:"variant_verdicts_path,omitempty"`

	// A single native Library decision, only for vcf/index estimates.
	SortedVCFStamps map[string][5]json.Number `json:"sorted_vcf_stamps,omitempty"`
}

// Clone returns a defensive copy of pctx preserving nil vs non-nil empty Allowed.
func (pctx PreflightContext) Clone() PreflightContext {
	cp := pctx
	if pctx.Allowed != nil {
		cp.Allowed = make([]string, len(pctx.Allowed))
		copy(cp.Allowed, pctx.Allowed)
	}
	cp.WorkingCopyOverrides = cloneMap(pctx.WorkingCopyOverrides)
	cp.SortedVCFStamps = maps.Clone(pctx.SortedVCFStamps)
	if pctx.ExpectedIdentity != nil {
		id := *pctx.ExpectedIdentity
		cp.ExpectedIdentity = &id
	}
	return cp
}

// OperationSpec describes an operation for both HTTP /v1/ops* and MCP tools/list.
type OperationSpec struct {
	Op             string         `json:"op"`
	ToolName       string         `json:"tool_name"`
	Command        string         `json:"command"`
	Kind           Kind           `json:"kind"`
	Summary        string         `json:"summary"`
	Description    string         `json:"description,omitempty"`
	Certification  string         `json:"certification"`
	Destructive    bool           `json:"destructive,omitempty"`
	Deletes        bool           `json:"deletes,omitempty"`
	InputSchema    map[string]any `json:"input_schema,omitempty"`
	ReadOnlySchema map[string]any `json:"read_only_schema,omitempty"`
}

// ToSummary projects spec onto the HTTP /v1/ops summary wire object.
func (spec OperationSpec) ToSummary() OperationSummary {
	return OperationSummary{
		Op:            spec.Op,
		Kind:          spec.Kind,
		Summary:       spec.Summary,
		Certification: spec.Certification,
		Destructive:   spec.Destructive,
	}
}

// LookupSpec describes a read-only server lookup tool (read_manifest, query_variants, report_section).
type LookupSpec struct {
	Name        string         `json:"name"`
	Route       string         `json:"route"`
	Summary     string         `json:"summary"`
	InputSchema map[string]any `json:"input_schema"`
}

// EstimateRequest carries inputs for POST /v1/estimate.
type EstimateRequest struct {
	Op                string           `json:"op"`
	Params            map[string]any   `json:"params"`
	JobID             string           `json:"job_id,omitempty"`
	Origin            *JobOrigin       `json:"origin,omitempty"`
	CheckDependencies bool             `json:"check_dependencies"`
	CallerChecks      bool             `json:"caller_checks"`
	Rerun             bool             `json:"rerun,omitempty"`
	Context           PreflightContext `json:"context"`
}

// PrepareRequest carries inputs for preparing a job submission before Manager.Submit.
type PrepareRequest struct {
	Op               string           `json:"op"`
	Params           map[string]any   `json:"params"`
	JobID            string           `json:"job_id,omitempty"`
	Origin           *JobOrigin       `json:"origin,omitempty"`
	ReadOnly         bool             `json:"read_only,omitempty"`
	Rerun            bool             `json:"rerun,omitempty"`
	AllowOnlineOnly  bool             `json:"allow_online_only,omitempty"`
	OnlineOnlyDigest string           `json:"online_only_digest,omitempty"`
	Context          PreflightContext `json:"context"`
}

// PreflightDiagnostic mirrors Diagnostic in src/wgsextract_cli/server/transport.py.
type PreflightDiagnostic struct {
	Code     string `json:"code"`
	Field    string `json:"field"`
	Severity string `json:"severity"`
	Message  string `json:"message"`
	Path     string `json:"path,omitempty"`
}

// PreparedSubmission is the validated output of domain preflight prior to NativeJobManager.Submit.
type PreparedSubmission struct {
	Op                       string               `json:"op"`
	Kind                     Kind                 `json:"kind"`
	Params                   map[string]any       `json:"params"`
	Outdir                   string               `json:"outdir"`
	IsolatedOutdir           bool                 `json:"isolated_outdir,omitempty"`
	WriteFolders             []string             `json:"write_folders"`
	Diagnostic               *PreflightDiagnostic `json:"diagnostic,omitempty"`
	OnlineOnlyFiles          []string             `json:"online_only_files,omitempty"`
	OnlineOnlyKeys           []string             `json:"online_only_keys,omitempty"`
	UnconfirmedReferences    []string             `json:"unconfirmed_references,omitempty"`
	UnconfirmedReferenceKeys []string             `json:"unconfirmed_reference_keys,omitempty"`
	UnconfirmedAnnotations   []string             `json:"unconfirmed_annotations,omitempty"`
	OnlineOnlyDigest         string               `json:"online_only_digest,omitempty"`
	ApprovedDownloadPlan     *string              `json:"approved_download_plan,omitempty"`
	ConversionEvidence       map[string]any       `json:"conversion_evidence,omitempty"`
	Deletes                  bool                 `json:"deletes,omitempty"`
}

// PreflightEvaluator delegates operation cataloging, resource estimation, and domain
// bioinformatics preflight (Order A: kept in Python; injectable with fakes in Go tests).
type PreflightEvaluator interface {
	ListOperations(ctx context.Context, pctx PreflightContext) ([]OperationSpec, error)
	DescribeOperation(ctx context.Context, opName string, pctx PreflightContext) (*OperationDescription, error)
	Estimate(ctx context.Context, req EstimateRequest) (map[string]any, error)
	PrepareSubmission(ctx context.Context, req PrepareRequest) (*PreparedSubmission, error)
}

// LookupEvaluator is an optional interface implemented alongside PreflightEvaluator
// to expose read-only server lookups (read_manifest, query_variants, report_section) to MCP.
type LookupEvaluator interface {
	ListLookups(ctx context.Context, pctx PreflightContext) ([]LookupSpec, error)
	RunLookup(ctx context.Context, name string, args map[string]any, pctx PreflightContext) (map[string]any, error)
}

// QueryLookupEvaluator is an optional interface for HTTP query-string lookups
// (/v1/manifest, /v1/variants, /v1/report) delegating query parsing to Python.
type QueryLookupEvaluator interface {
	RunLookupQuery(ctx context.Context, name string, query map[string][]string, pctx PreflightContext) (map[string]any, error)
}

// ServerQueryEvaluator is an optional interface implemented alongside PreflightEvaluator
// for host capability and working-copy cache routes (/v1/system, /v1/working-copies).
type ServerQueryEvaluator interface {
	Capabilities(ctx context.Context, pctx PreflightContext) (*Capabilities, error)
	ListWorkingCopies(ctx context.Context, pctx PreflightContext) (*WorkingCopies, error)
	RemoveWorkingCopy(ctx context.Context, id string, pctx PreflightContext) (*WorkingCopyRemoved, error)
}

// PreparedBatchMember is one validated job inside a PreparedAnalysisBatch.
type PreparedBatchMember struct {
	ID string `json:"id"`
	PreparedSubmission
}

// PreparedAnalysisBatch is the validated output of prepare_analysis_batch.
type PreparedAnalysisBatch struct {
	Members                  []PreparedBatchMember `json:"members"`
	OnlineOnlyFiles          []string              `json:"online_only_files,omitempty"`
	OnlineOnlyKeys           []string              `json:"online_only_keys,omitempty"`
	UnconfirmedReferences    []string              `json:"unconfirmed_references,omitempty"`
	UnconfirmedReferenceKeys []string              `json:"unconfirmed_reference_keys,omitempty"`
	UnconfirmedAnnotations   []string              `json:"unconfirmed_annotations,omitempty"`
	OnlineOnlyDigest         string                `json:"online_only_digest,omitempty"`
}

// JobCoverageRequest carries inputs for job_coverage.
type JobCoverageRequest struct {
	Job          map[string]any    `json:"job"`
	BinsIdentity *ArtifactIdentity `json:"bins_identity,omitempty"`
	Context      PreflightContext  `json:"context"`
}

// RerunPlanRequest carries inputs for describe_rerun.
type RerunPlanRequest struct {
	Job              map[string]any   `json:"job"`
	Review           bool             `json:"review,omitempty"`
	AllowOnlineOnly  bool             `json:"allow_online_only,omitempty"`
	OnlineOnlyDigest string           `json:"online_only_digest,omitempty"`
	Context          PreflightContext `json:"context"`
}

// PrepareRerunRequest carries inputs for prepare_rerun.
type PrepareRerunRequest struct {
	Job                map[string]any   `json:"job"`
	JobID              string           `json:"job_id,omitempty"`
	Resume             bool             `json:"resume,omitempty"`
	Offline            bool             `json:"offline,omitempty"`
	Download           bool             `json:"download,omitempty"`
	Network            string           `json:"network,omitempty"`
	Plan               string           `json:"plan,omitempty"`
	AllowLargeDownload bool             `json:"allow_large_download,omitempty"`
	AllowOnlineOnly    bool             `json:"allow_online_only,omitempty"`
	OnlineOnlyDigest   string           `json:"online_only_digest,omitempty"`
	Context            PreflightContext `json:"context"`
}

// AlternateOutputRequest carries inputs for prepare_alternate_output.
type AlternateOutputRequest struct {
	Job              map[string]any   `json:"job"`
	Outdir           string           `json:"outdir"`
	Check            bool             `json:"check,omitempty"`
	AllowOnlineOnly  bool             `json:"allow_online_only,omitempty"`
	OnlineOnlyDigest string           `json:"online_only_digest,omitempty"`
	Context          PreflightContext `json:"context"`
}

// AlternateOutputResult is the typed response from prepare_alternate_output.
type AlternateOutputResult struct {
	Check      bool                `json:"check"`
	Estimate   map[string]any      `json:"estimate,omitempty"`
	Submission *PreparedSubmission `json:"submission,omitempty"`
}

// PublicDownloadResult is the typed response from prepare_public_download.
type PublicDownloadResult struct {
	Review     bool                `json:"review"`
	Plan       map[string]any      `json:"plan,omitempty"`
	Submission *PreparedSubmission `json:"submission,omitempty"`
}

// PublicDownloadEvaluator is an optional interface implemented alongside PreflightEvaluator
// for guarded public download review and consented launch (POST /v1/{data,ref}/downloads).
type PublicDownloadEvaluator interface {
	PreparePublicDownload(ctx context.Context, body map[string]any, jobID string, pctx PreflightContext) (*PublicDownloadResult, error)
}

type preflightUnwrapper interface {
	unwrapPreflight() (*limitedPreflightEvaluator, PreflightEvaluator)
}

// SupportsPublicDownload reports whether eval (unwrapping any LimitPreflightEvaluator)
// implements PublicDownloadEvaluator.
func SupportsPublicDownload(eval PreflightEvaluator) bool {
	if eval == nil {
		return false
	}
	if u, ok := eval.(preflightUnwrapper); ok {
		_, inner := u.unwrapPreflight()
		_, ok = inner.(PublicDownloadEvaluator)
		return ok
	}
	_, ok := eval.(PublicDownloadEvaluator)
	return ok
}

// PreparePublicDownload invokes PreparePublicDownload on eval (honoring any LimitPreflightEvaluator semaphore).
// Returns (nil, nil) if eval does not implement PublicDownloadEvaluator.
func PreparePublicDownload(
	ctx context.Context,
	eval PreflightEvaluator,
	body map[string]any,
	jobID string,
	pctx PreflightContext,
) (*PublicDownloadResult, bool, error) {
	if eval == nil {
		return nil, false, nil
	}
	if u, ok := eval.(preflightUnwrapper); ok {
		lim, inner := u.unwrapPreflight()
		dl, ok := inner.(PublicDownloadEvaluator)
		if !ok {
			return nil, false, nil
		}
		release, err := lim.acquire()
		if err != nil {
			return nil, true, err
		}
		defer release()
		res, err := dl.PreparePublicDownload(ctx, body, jobID, pctx)
		return res, true, err
	}
	dl, ok := eval.(PublicDownloadEvaluator)
	if !ok {
		return nil, false, nil
	}
	res, err := dl.PreparePublicDownload(ctx, body, jobID, pctx)
	return res, true, err
}

// UnwrapPythonPreflight returns the underlying *PythonPreflightEvaluator when present.
func UnwrapPythonPreflight(eval PreflightEvaluator) *PythonPreflightEvaluator {
	if eval == nil {
		return nil
	}
	if u, ok := eval.(preflightUnwrapper); ok {
		_, inner := u.unwrapPreflight()
		if py, ok := inner.(*PythonPreflightEvaluator); ok {
			return py
		}
	}
	if py, ok := eval.(*PythonPreflightEvaluator); ok {
		return py
	}
	return nil
}

// LibraryScanRequest carries inputs for quick/deep folder scanning via plan_helper.py.
type LibraryScanRequest struct {
	Path            string            `json:"path"`
	Layout          string            `json:"layout"`
	OriginMode      string            `json:"origin_mode"`
	Depth           string            `json:"depth"`
	MyGenomesRoot   string            `json:"mygenomes_root"`
	ScanRoots       []string          `json:"scan_roots"`
	RegistryOrigins map[string]string `json:"registry_origins,omitempty"`
	Context         PreflightContext  `json:"context"`
}

// LibraryScanQuickResult is returned by RunLibraryScanQuick.
type LibraryScanQuickResult struct {
	Plan     *LibraryScanPlan
	Progress LibraryScanProgress
}

// LibraryImportRequest carries inputs for applying a reviewed scan plan via plan_helper.py.
type LibraryImportRequest struct {
	Plan            map[string]any    `json:"plan"`
	Retained        bool              `json:"retained"`
	MyGenomesRoot   string            `json:"mygenomes_root"`
	ScanRoots       []string          `json:"scan_roots"`
	RegistryOrigins map[string]string `json:"registry_origins,omitempty"`
	Context         PreflightContext  `json:"context"`
}

// LibraryScanEvaluator is an optional interface for native /v1/library/scan and /v1/library/import.
type LibraryScanEvaluator interface {
	LibraryScanQuick(ctx context.Context, req LibraryScanRequest) (*LibraryScanQuickResult, error)
	LibraryScanValidate(ctx context.Context, req LibraryScanRequest) error
	LibraryImport(ctx context.Context, req LibraryImportRequest) ([]LibraryImportItem, error)
}

// RunLibraryScanQuick invokes LibraryScanQuick on eval (honoring LimitPreflightEvaluator).
func RunLibraryScanQuick(ctx context.Context, eval PreflightEvaluator, req LibraryScanRequest) (*LibraryScanQuickResult, bool, error) {
	if eval == nil {
		return nil, false, nil
	}
	if u, ok := eval.(preflightUnwrapper); ok {
		lim, inner := u.unwrapPreflight()
		se, ok := inner.(LibraryScanEvaluator)
		if !ok {
			return nil, false, nil
		}
		release, err := lim.acquire()
		if err != nil {
			return nil, true, err
		}
		defer release()
		res, err := se.LibraryScanQuick(ctx, req)
		return res, true, err
	}
	se, ok := eval.(LibraryScanEvaluator)
	if !ok {
		return nil, false, nil
	}
	res, err := se.LibraryScanQuick(ctx, req)
	return res, true, err
}

// RunLibraryScanValidate invokes LibraryScanValidate on eval (honoring LimitPreflightEvaluator).
func RunLibraryScanValidate(ctx context.Context, eval PreflightEvaluator, req LibraryScanRequest) (bool, error) {
	if eval == nil {
		return false, nil
	}
	if u, ok := eval.(preflightUnwrapper); ok {
		lim, inner := u.unwrapPreflight()
		se, ok := inner.(LibraryScanEvaluator)
		if !ok {
			return false, nil
		}
		release, err := lim.acquire()
		if err != nil {
			return true, err
		}
		defer release()
		return true, se.LibraryScanValidate(ctx, req)
	}
	se, ok := eval.(LibraryScanEvaluator)
	if !ok {
		return false, nil
	}
	return true, se.LibraryScanValidate(ctx, req)
}

// RunLibraryImport invokes LibraryImport on eval (honoring LimitPreflightEvaluator).
func RunLibraryImport(ctx context.Context, eval PreflightEvaluator, req LibraryImportRequest) ([]LibraryImportItem, bool, error) {
	if eval == nil {
		return nil, false, nil
	}
	if u, ok := eval.(preflightUnwrapper); ok {
		lim, inner := u.unwrapPreflight()
		se, ok := inner.(LibraryScanEvaluator)
		if !ok {
			return nil, false, nil
		}
		release, err := lim.acquire()
		if err != nil {
			return nil, true, err
		}
		defer release()
		res, err := se.LibraryImport(ctx, req)
		return res, true, err
	}
	se, ok := eval.(LibraryScanEvaluator)
	if !ok {
		return nil, false, nil
	}
	res, err := se.LibraryImport(ctx, req)
	return res, true, err
}

// JobWorkflowEvaluator is an optional interface implemented alongside PreflightEvaluator
// for native job coverage, analysis-batch preflight, guarded rerun, and alternate-output routes.
type JobWorkflowEvaluator interface {
	JobCoverage(ctx context.Context, req JobCoverageRequest) (*CoverageOutcome, error)
	PrepareAnalysisBatch(ctx context.Context, body map[string]any, allowOnlineOnly bool, onlineOnlyDigest string, pctx PreflightContext) (*PreparedAnalysisBatch, error)
	DescribeRerun(ctx context.Context, req RerunPlanRequest) (map[string]any, error)
	PrepareRerun(ctx context.Context, req PrepareRerunRequest) (*PreparedSubmission, error)
	PrepareAlternateOutput(ctx context.Context, req AlternateOutputRequest) (*AlternateOutputResult, error)
}

// ComputeOnlineOnlyDigest computes the exact SHA-256 digest matching
// online_only_approval.online_only_digest() in Python:
// sha256(json.dumps(sorted(set(approval_keys))).encode("ascii")).hexdigest().
func ComputeOnlineOnlyDigest(approvalKeys []string) string {
	seen := make(map[string]struct{}, len(approvalKeys))
	unique := make([]string, 0, len(approvalKeys))
	for _, k := range approvalKeys {
		if _, dup := seen[k]; dup {
			continue
		}
		seen[k] = struct{}{}
		unique = append(unique, k)
	}
	sort.Strings(unique)
	encoded := encodePythonJSONStringArrayASCII(unique)
	sum := sha256.Sum256(encoded)
	return hex.EncodeToString(sum[:])
}

// encodePythonJSONStringArrayASCII matches Python's json.dumps(list_of_strings) with
// default separators=(", ", ": ") and ensure_ascii=True.
func encodePythonJSONStringArrayASCII(items []string) []byte {
	var buf bytes.Buffer
	buf.WriteByte('[')
	for i, s := range items {
		if i > 0 {
			buf.WriteString(", ")
		}
		writePythonJSONStringASCII(&buf, s)
	}
	buf.WriteByte(']')
	return buf.Bytes()
}

func writePythonJSONStringASCII(buf *bytes.Buffer, s string) {
	buf.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\b':
			buf.WriteString(`\b`)
		case '\f':
			buf.WriteString(`\f`)
		case '\n':
			buf.WriteString(`\n`)
		case '\r':
			buf.WriteString(`\r`)
		case '\t':
			buf.WriteString(`\t`)
		default:
			if r < 0x20 {
				fmt.Fprintf(buf, `\u%04x`, r)
			} else if r <= 0x7e {
				buf.WriteByte(byte(r))
			} else if r <= 0xffff {
				fmt.Fprintf(buf, `\u%04x`, r)
			} else {
				r1, r2 := utf16.EncodeRune(r)
				fmt.Fprintf(buf, `\u%04x\u%04x`, r1, r2)
			}
		}
	}
	buf.WriteByte('"')
}

var knownPathParamFields = map[string]struct{}{
	"input":        {},
	"input2":       {},
	"inputs":       {},
	"r1":           {},
	"r2":           {},
	"vcf_input":    {},
	"vcf_inputs":   {},
	"proband":      {},
	"mother":       {},
	"father":       {},
	"ann_vcf":      {},
	"extra_vcf":    {},
	"outdir":       {},
	"output":       {},
	"output_r2":    {},
	"save_answers": {},
	"directory":    {},
	"alignment":    {},
	"gvcf":         {},
	"paths":        {},
}

var knownReadInputParamFields = map[string]struct{}{
	"input":      {},
	"input2":     {},
	"inputs":     {},
	"r1":         {},
	"r2":         {},
	"vcf_input":  {},
	"vcf_inputs": {},
	"proband":    {},
	"mother":     {},
	"father":     {},
	"ann_vcf":    {},
	"extra_vcf":  {},
	"alignment":  {},
	"gvcf":       {},
}

var refLikeParamFields = map[string]struct{}{
	"ref":       {},
	"input_ref": {},
}

// ValidateSubmissionAdmission enforces Go-side admission invariants before NativeJobManager.Submit:
//  1. Guarded removal / conversion-receipt availability check (501 not_supported).
//  2. Destructive-operation authorization independent of path scope (403 destructive).
//  3. Blocking preflight diagnostics (400).
//  4. Option B (#2616) path confinement (403 path_not_allowed, including fail-closed non-nil empty Allowed: []string{}).
//  5. Option B (#2616) output directory writability (403 output_not_writable).
//  6. Online-only & unconfirmed-reference disclosure + constant-time digest verification (409 file_online_only / reference_unconfirmed).
//
// Returns the approved online-only path keys to forward to worker.py.
func ValidateSubmissionAdmission(
	sub *PreparedSubmission,
	pctx PreflightContext,
	allowOnlineOnly bool,
	providedDigest string,
) ([]string, error) {
	if sub == nil {
		return nil, &RequestError{
			Status:  http.StatusInternalServerError,
			Code:    "internal",
			Message: "Preflight returned an empty submission.",
		}
	}
	// Keep destructive authorization completely independent of path scope (pctx.Allowed == nil
	// must NEVER bypass AllowDestructive).
	if sub.Deletes && !pctx.AllowDestructive {
		if !(sub.Op == ReferenceRemovalOp && pctx.AllowReferenceRemoval) {
			return nil, &RequestError{
				Status:  http.StatusForbidden,
				Code:    "destructive",
				Message: fmt.Sprintf("%s would delete data; the server does that only when started with --allow-destructive.", sub.Op),
			}
		}
	}
	if sub.Op == ReferenceRemovalOp && !pctx.AllowDestructive {
		expected, _ := sub.Params["expected"].(string)
		if strings.TrimSpace(expected) == "" {
			return nil, &RequestError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "Confirm the current catalog entry with its removal token.",
			}
		}
	}
	if sub.Diagnostic != nil && strings.EqualFold(sub.Diagnostic.Severity, "error") {
		code := sub.Diagnostic.Code
		if code == "" {
			code = "usage"
		}
		status := http.StatusBadRequest
		if code == "path_not_allowed" || code == "output_not_writable" {
			status = http.StatusForbidden
		}
		return nil, &RequestError{
			Status:  status,
			Code:    code,
			Message: sub.Diagnostic.Message,
		}
	}

	// Enforce path confinement on all explicit path parameters and write targets whenever
	// pctx.Allowed is non-nil (non-nil empty []string{} denies all paths!).
	if pctx.Allowed != nil {
		if err := ValidateAllowedRoots(pctx.Allowed); err != nil {
			return nil, err
		}
		if err := validateSubmissionPathsAllowed(sub, pctx.Allowed, pctx.CatalogRoot); err != nil {
			return nil, err
		}
	}

	// Enforce Option B (#2616) output writability for mutating/job operations.
	kind := sub.Kind
	if kind == "" {
		kind = KindJob
	}
	if kind == KindJob {
		if err := validateOutputFoldersWritable(sub, pctx.Allowed); err != nil {
			return nil, err
		}
	}

	// Enforce online-only / unconfirmed-reference 409 disclosure & digest approval.
	needsApproval := len(sub.OnlineOnlyFiles) > 0 ||
		len(sub.OnlineOnlyKeys) > 0 ||
		len(sub.UnconfirmedReferences) > 0 ||
		len(sub.UnconfirmedReferenceKeys) > 0 ||
		sub.OnlineOnlyDigest != ""
	if !needsApproval {
		return nil, nil
	}

	expectedDigest := strings.TrimSpace(sub.OnlineOnlyDigest)
	if expectedDigest == "" {
		approvalKeys := make([]string, 0, len(sub.OnlineOnlyKeys)+len(sub.UnconfirmedReferenceKeys))
		approvalKeys = append(approvalKeys, sub.OnlineOnlyKeys...)
		for _, k := range sub.UnconfirmedReferenceKeys {
			if strings.HasPrefix(k, UnconfirmedReferencePrefix) {
				approvalKeys = append(approvalKeys, k)
			} else {
				approvalKeys = append(approvalKeys, UnconfirmedReferencePrefix+k)
			}
		}
		expectedDigest = ComputeOnlineOnlyDigest(approvalKeys)
	}

	provided := strings.TrimSpace(providedDigest)
	if allowOnlineOnly && provided != "" &&
		len(provided) == len(expectedDigest) &&
		subtle.ConstantTimeCompare([]byte(provided), []byte(expectedDigest)) == 1 {
		if len(sub.OnlineOnlyKeys) > 0 {
			cp := make([]string, len(sub.OnlineOnlyKeys))
			copy(cp, sub.OnlineOnlyKeys)
			return cp, nil
		}
		return []string{}, nil
	}

	files := make([]string, len(sub.OnlineOnlyFiles))
	copy(files, sub.OnlineOnlyFiles)
	refs := make([]string, len(sub.UnconfirmedReferences))
	copy(refs, sub.UnconfirmedReferences)

	code := defaultJobsPolicy.ReferenceUnconfirmedCode()
	if len(files) > 0 {
		code = defaultJobsPolicy.OnlineOnlyRefusalCode()
	}
	var msgParts []string
	if len(files) > 0 {
		msgParts = append(msgParts, fmt.Sprintf("Make %s available on this device first.", strings.Join(files, ", ")))
	}
	if len(refs) > 0 {
		annSet := make(map[string]struct{}, len(sub.UnconfirmedAnnotations))
		for _, a := range sub.UnconfirmedAnnotations {
			annSet[a] = struct{}{}
		}
		for _, r := range refs {
			if _, isAnn := annSet[r]; isAnn {
				msgParts = append(msgParts, fmt.Sprintf("Could not inspect %s to select an annotation table. Set ann_vcf explicitly or make the annotation data available on this device.", r))
			} else {
				msgParts = append(msgParts, fmt.Sprintf("Could not confirm reference data in %s; choose the reference explicitly, or allow online-only files.", r))
			}
		}
	}
	msg := strings.Join(msgParts, " ")
	if msg == "" {
		msg = "Approve online-only inputs before running this job."
	}
	if allowOnlineOnly && provided != "" {
		msg = "The online-only files or the unconfirmed reference changed since they were approved; review them again. " + msg
	}

	return nil, &RequestError{
		Status:  defaultJobsPolicy.OnlineOnlyRefusalHTTPStatus(),
		Code:    code,
		Message: msg,
		OnlineOnly: &OnlineOnlyDisclosure{
			Files:      files,
			References: refs,
			Digest:     expectedDigest,
		},
	}
}

// ValidateBatchAdmission enforces Go-side admission invariants for every member of an
// analysis batch plus the batch-wide union online-only/unconfirmed-reference digest check.
// It returns one per-member slice of approved online-only keys so each worker receives
// only its own member's online-only paths rather than the batch-wide union.
func ValidateBatchAdmission(
	batch *PreparedAnalysisBatch,
	pctx PreflightContext,
	allowOnlineOnly bool,
	providedDigest string,
) ([][]string, error) {
	if batch == nil || len(batch.Members) == 0 {
		return nil, &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "Choose an analysis and 1–128 distinct jobs.",
		}
	}
	if pctx.Allowed != nil {
		if err := ValidateAllowedRoots(pctx.Allowed); err != nil {
			return nil, err
		}
	}
	seenIDs := make(map[string]struct{}, len(batch.Members))
	for i := range batch.Members {
		member := &batch.Members[i]
		if err := RequireUUIDv4(member.ID); err != nil {
			return nil, err
		}
		if _, dup := seenIDs[member.ID]; dup {
			return nil, &RequestError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "Choose an analysis and 1–128 distinct jobs.",
			}
		}
		seenIDs[member.ID] = struct{}{}

		sub := &member.PreparedSubmission
		if IsGuardedRemovalOrReceiptOp(sub.Op) {
			return nil, &RequestError{
				Status:  http.StatusNotImplemented,
				Code:    "not_supported",
				Message: fmt.Sprintf("Guarded operation %q is not yet available in native job-manager mode.", sub.Op),
			}
		}
		if sub.Deletes && !pctx.AllowDestructive {
			return nil, &RequestError{
				Status:  http.StatusForbidden,
				Code:    "destructive",
				Message: fmt.Sprintf("%s would delete data; the server does that only when started with --allow-destructive.", sub.Op),
			}
		}
		if sub.Diagnostic != nil && strings.EqualFold(sub.Diagnostic.Severity, "error") {
			code := sub.Diagnostic.Code
			if code == "" {
				code = "usage"
			}
			status := http.StatusBadRequest
			if code == "path_not_allowed" || code == "output_not_writable" {
				status = http.StatusForbidden
			}
			return nil, &RequestError{
				Status:  status,
				Code:    code,
				Message: sub.Diagnostic.Message,
			}
		}
		if pctx.Allowed != nil {
			if err := validateSubmissionPathsAllowed(sub, pctx.Allowed, pctx.CatalogRoot); err != nil {
				return nil, err
			}
		}
		kind := sub.Kind
		if kind == "" {
			kind = KindJob
		}
		if kind == KindJob {
			if err := validateOutputFoldersWritable(sub, pctx.Allowed); err != nil {
				return nil, err
			}
		}
	}

	// Enforce the batch-wide union online-only / unconfirmed-reference approval.
	unionSub := &PreparedSubmission{
		Op:                       "batch",
		Kind:                     KindQuery,
		OnlineOnlyFiles:          batch.OnlineOnlyFiles,
		OnlineOnlyKeys:           batch.OnlineOnlyKeys,
		UnconfirmedReferences:    batch.UnconfirmedReferences,
		UnconfirmedReferenceKeys: batch.UnconfirmedReferenceKeys,
		UnconfirmedAnnotations:   batch.UnconfirmedAnnotations,
		OnlineOnlyDigest:         batch.OnlineOnlyDigest,
	}
	if _, err := ValidateSubmissionAdmission(unionSub, PreflightContext{}, allowOnlineOnly, providedDigest); err != nil {
		return nil, err
	}

	approvedUnion := make(map[string]struct{}, len(batch.OnlineOnlyKeys)+len(batch.UnconfirmedReferenceKeys))
	for _, k := range batch.OnlineOnlyKeys {
		approvedUnion[k] = struct{}{}
	}
	for _, k := range batch.UnconfirmedReferenceKeys {
		if strings.HasPrefix(k, UnconfirmedReferencePrefix) {
			approvedUnion[k] = struct{}{}
		} else {
			approvedUnion[UnconfirmedReferencePrefix+k] = struct{}{}
		}
	}

	perMember := make([][]string, len(batch.Members))
	for i := range batch.Members {
		sub := &batch.Members[i].PreparedSubmission
		memberNeeds := len(sub.OnlineOnlyFiles) > 0 ||
			len(sub.OnlineOnlyKeys) > 0 ||
			len(sub.UnconfirmedReferences) > 0 ||
			len(sub.UnconfirmedReferenceKeys) > 0 ||
			strings.TrimSpace(sub.OnlineOnlyDigest) != ""
		if !memberNeeds {
			continue
		}
		covered := len(sub.OnlineOnlyKeys)+len(sub.UnconfirmedReferenceKeys) > 0
		if covered {
			for _, k := range sub.OnlineOnlyKeys {
				if _, ok := approvedUnion[k]; !ok {
					covered = false
					break
				}
			}
		}
		if covered {
			for _, k := range sub.UnconfirmedReferenceKeys {
				norm := k
				if !strings.HasPrefix(norm, UnconfirmedReferencePrefix) {
					norm = UnconfirmedReferencePrefix + norm
				}
				if _, ok := approvedUnion[norm]; !ok {
					covered = false
					break
				}
			}
		}
		if !covered {
			// Refuse any member whose online-only or unconfirmed-reference keys are not
			// covered by the approved batch union (matching Submission.require_approved).
			checkAllow := len(approvedUnion) > 0
			checkDigest := ""
			if checkAllow {
				checkDigest = "uncovered"
			}
			_, err := ValidateSubmissionAdmission(sub, PreflightContext{}, checkAllow, checkDigest)
			if err != nil {
				return nil, err
			}
			return nil, &RequestError{
				Status:  defaultJobsPolicy.OnlineOnlyRefusalHTTPStatus(),
				Code:    defaultJobsPolicy.OnlineOnlyRefusalCode(),
				Message: "Approve online-only inputs before running this job.",
			}
		}
		if len(sub.OnlineOnlyKeys) > 0 {
			cp := make([]string, len(sub.OnlineOnlyKeys))
			copy(cp, sub.OnlineOnlyKeys)
			perMember[i] = cp
		}
	}
	return perMember, nil
}

// IsNetworkOrDevicePath reports whether raw would reach the network or a device path
// on Windows: UNC (\\host\share, //host/share), extended/device paths (\\?\, \\.\, \??\),
// with either slash direction. Refused lexically on every OS before touching the filesystem,
// matching is_network_path() in src/wgsextract_cli/core/folder_scope.py.
func IsNetworkOrDevicePath(raw string) bool {
	if raw == "" {
		return false
	}
	headLen := len(raw)
	if headLen > 4 {
		headLen = 4
	}
	head := strings.ReplaceAll(raw[:headLen], "/", `\`)
	return strings.HasPrefix(head, `\\`) || head == `\??\`
}

// ValidateAllowedRoots lexically rejects NUL bytes and network/device paths in configured
// allowed roots before anything touches the filesystem or initializes PathGuard.
func ValidateAllowedRoots(roots []string) error {
	for _, root := range roots {
		if strings.ContainsRune(root, '\x00') {
			return &RequestError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "Allowed folders must not contain NUL characters.",
			}
		}
		if IsNetworkOrDevicePath(root) {
			return &RequestError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "Allowed folders must be local paths, not network or device paths.",
			}
		}
		if root == "~" || strings.HasPrefix(root, "~/") || strings.HasPrefix(root, `~\`) {
			if home, err := os.UserHomeDir(); err == nil && home != "" {
				expanded := home + root[1:]
				if IsNetworkOrDevicePath(expanded) {
					return &RequestError{
						Status:  http.StatusBadRequest,
						Code:    "usage",
						Message: "Allowed folders must be local paths, not network or device paths.",
					}
				}
			}
		}
	}
	return nil
}

// ValidateLookupPath validates a read-only lookup path against lexical safety and allowed roots
// before the server inspects or opens the file.
func ValidateLookupPath(field, raw string, allowed []string) error {
	if allowed != nil {
		if err := ValidateAllowedRoots(allowed); err != nil {
			return err
		}
	}
	return checkPathAllowed(field, raw, allowed)
}

func isNetworkOrUNCPath(raw string) bool {
	return IsNetworkOrDevicePath(raw)
}

func hasParentSegment(raw string) bool {
	cleaned := strings.ReplaceAll(raw, `\`, "/")
	for _, seg := range strings.Split(cleaned, "/") {
		if seg == ".." {
			return true
		}
	}
	return false
}

func checkPathAllowed(field, raw string, allowed []string) error {
	if raw == "" {
		return nil
	}
	if strings.ContainsRune(raw, '\x00') {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: fmt.Sprintf("%q contains a NUL character.", field),
		}
	}
	if hasParentSegment(raw) {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: fmt.Sprintf("%q must not contain a '..' component.", field),
		}
	}
	if isNetworkOrUNCPath(raw) {
		return &RequestError{
			Status:  http.StatusForbidden,
			Code:    "path_not_allowed",
			Message: fmt.Sprintf("%q: network paths are not allowed.", field),
		}
	}
	if !filepath.IsAbs(raw) {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: fmt.Sprintf("%q must be an absolute path, not %q.", field, raw),
		}
	}
	if allowed == nil {
		return nil
	}
	if len(allowed) == 0 {
		return &RequestError{
			Status:  http.StatusForbidden,
			Code:    "path_not_allowed",
			Message: fmt.Sprintf("%q: %s is outside the folders this server may use (serve --allow DIR, or config server_allowed_paths).", field, raw),
		}
	}
	resolved, err := resolvePathWithNearestAncestor(raw)
	if err != nil {
		return &RequestError{
			Status:  http.StatusForbidden,
			Code:    "path_not_allowed",
			Message: fmt.Sprintf("%q: %s is outside the folders this server may use.", field, raw),
		}
	}
	if !isPathWithinAllowed(resolved, allowed) {
		return &RequestError{
			Status:  http.StatusForbidden,
			Code:    "path_not_allowed",
			Message: fmt.Sprintf("%q: %s is outside the folders this server may use (serve --allow DIR, or config server_allowed_paths).", field, raw),
		}
	}
	return nil
}

// resolvePathWithNearestAncestor resolves symlinks for target if it exists, or resolves
// symlinks for its nearest existing ancestor and re-attaches the remaining relative tail.
func resolvePathWithNearestAncestor(target string) (string, error) {
	cleaned := filepath.Clean(target)
	if resolved, err := filepath.EvalSymlinks(cleaned); err == nil {
		return filepath.Clean(resolved), nil
	}
	var tail []string
	cur := cleaned
	for {
		parent := filepath.Dir(cur)
		if parent == cur {
			return cleaned, nil
		}
		tail = append(tail, filepath.Base(cur))
		cur = parent
		if resolved, err := filepath.EvalSymlinks(cur); err == nil {
			out := resolved
			for i := len(tail) - 1; i >= 0; i-- {
				out = filepath.Join(out, tail[i])
			}
			return filepath.Clean(out), nil
		}
	}
}

func isBareOutputName(raw string) bool {
	if raw == "" || raw == "." || raw == ".." || strings.HasPrefix(raw, "~") {
		return false
	}
	if strings.ContainsAny(raw, `/\`) || filepath.IsAbs(raw) {
		return false
	}
	// Reject Windows drive-relative paths like "D:evil.fq".
	if len(raw) >= 2 && raw[1] == ':' && ((raw[0] >= 'a' && raw[0] <= 'z') || (raw[0] >= 'A' && raw[0] <= 'Z')) {
		return false
	}
	return true
}

func checkOutputNameAllowed(field, raw, outdir string, allowed []string) error {
	if raw == "" {
		return nil
	}
	if strings.HasPrefix(raw, "~") {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: fmt.Sprintf("%q: name a file by its absolute path, not ~.", field),
		}
	}
	if raw == "." || raw == ".." {
		return &RequestError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: fmt.Sprintf("%q: name a file, not %q.", field, raw),
		}
	}
	if isBareOutputName(raw) {
		if outdir == "" {
			return nil
		}
		return checkPathAllowed(field, filepath.Join(outdir, raw), allowed)
	}
	return checkPathAllowed(field, raw, allowed)
}

func validateSubmissionPathsAllowed(sub *PreparedSubmission, allowed []string, catalogRoot string) error {
	if sub.Outdir != "" {
		if err := checkPathAllowed("outdir", sub.Outdir, allowed); err != nil {
			return err
		}
	}
	for _, folder := range sub.WriteFolders {
		if folder == "" {
			continue
		}
		if err := checkPathAllowed("outdir", folder, allowed); err != nil {
			return err
		}
	}
	var catalogFiles map[string]struct{}
	catalogLoaded := false
	isCatalogAllowed := func(raw string) bool {
		// Never override non-nil empty deny-all allowed roots, lexical rejections,
		// network/UNC paths, non-absolute paths, or ".." traversal components.
		if len(allowed) == 0 || strings.TrimSpace(catalogRoot) == "" {
			return false
		}
		if raw == "" || strings.ContainsRune(raw, 0) || isNetworkOrUNCPath(raw) || !filepath.IsAbs(raw) {
			return false
		}
		for _, seg := range strings.FieldsFunc(raw, func(r rune) bool { return r == '/' || r == '\\' }) {
			if seg == ".." {
				return false
			}
		}
		if !catalogLoaded {
			catalogFiles = library.CatalogAllowedInputPaths(context.Background(), catalogRoot)
			catalogLoaded = true
		}
		if len(catalogFiles) == 0 {
			return false
		}
		cleaned := filepath.Clean(raw)
		if _, ok := catalogFiles[library.PathKey(cleaned)]; !ok {
			return false
		}
		// Verify the exact path is a non-symlink regular file under a non-symlink parent chain.
		parentFD, err := confined.OpenDirNoFollow(filepath.Dir(cleaned))
		if err != nil {
			return false
		}
		defer parentFD.Close()
		meta, merr := confined.StatChildNoFollow(parentFD, filepath.Base(cleaned))
		return merr == nil && !meta.IsSymlink && meta.IsRegular
	}
	checkInputPath := func(field, raw string) error {
		if err := checkPathAllowed(field, raw, allowed); err != nil {
			if isCatalogAllowed(raw) {
				return nil
			}
			return err
		}
		return nil
	}
	fastqConvert := sub.Op == "reads/convert" && strParam(sub.Params, "to") == "fastq"
	for key, val := range sub.Params {
		fastqOutputField := fastqConvert && (key == "r1" || key == "r2" || key == "se")
		_, isPathField := knownPathParamFields[key]
		_, isRefField := refLikeParamFields[key]
		if !isPathField && !isRefField && !fastqOutputField {
			continue
		}
		_, isReadInput := knownReadInputParamFields[key]
		if key == "paths" && sub.Op == "sign/create" {
			isReadInput = true
		}
		if fastqOutputField {
			isReadInput = false
		}
		checkFn := func(field, raw string) error {
			if fastqOutputField {
				return checkOutputNameAllowed(field, raw, sub.Outdir, allowed)
			}
			return checkPathAllowed(field, raw, allowed)
		}
		if isReadInput {
			checkFn = checkInputPath
		}
		switch typed := val.(type) {
		case string:
			if typed == "" {
				continue
			}
			if isRefField && !filepath.IsAbs(typed) && !strings.ContainsAny(typed, `/\`) {
				continue
			}
			if err := checkFn(key, typed); err != nil {
				return err
			}
		case []string:
			for _, item := range typed {
				if item == "" {
					continue
				}
				if err := checkFn(key, item); err != nil {
					return err
				}
			}
		case []any:
			for _, rawItem := range typed {
				item, ok := rawItem.(string)
				if !ok || item == "" {
					continue
				}
				if err := checkFn(key, item); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

func validateOutputFoldersWritable(sub *PreparedSubmission, allowed []string) error {
	seen := make(map[string]struct{})
	targets := make([]string, 0, 1+len(sub.WriteFolders))
	if sub.Outdir != "" {
		seen[sub.Outdir] = struct{}{}
		targets = append(targets, sub.Outdir)
	}
	for _, f := range sub.WriteFolders {
		if f == "" {
			continue
		}
		if _, ok := seen[f]; ok {
			continue
		}
		seen[f] = struct{}{}
		targets = append(targets, f)
	}
	for _, target := range targets {
		if err := checkDirectoryWritable(target, allowed); err != nil {
			return err
		}
	}
	return nil
}

func checkDirectoryWritable(target string, allowed []string) error {
	cleaned := filepath.Clean(target)
	if allowed != nil {
		if err := checkPathAllowed("outdir", cleaned, allowed); err != nil {
			return err
		}
	}
	existingDir, err := findExistingOutputDirectory(cleaned)
	if err != nil {
		return err
	}
	existingWithinAllowed := true
	if allowed != nil {
		resolvedTarget, rerr := resolvePathWithNearestAncestor(cleaned)
		if rerr != nil || !isPathWithinAllowed(filepath.Clean(resolvedTarget), allowed) {
			return &RequestError{
				Status:  http.StatusForbidden,
				Code:    "path_not_allowed",
				Message: fmt.Sprintf("Output folder %s resolves outside allowed folders.", target),
			}
		}
		resolvedExisting, eerr := filepath.EvalSymlinks(existingDir)
		existingWithinAllowed = eerr == nil && isPathWithinAllowed(filepath.Clean(resolvedExisting), allowed)
	}
	if !dirEffectiveWritable(existingDir) {
		return &RequestError{
			Status:  http.StatusForbidden,
			Code:    "output_not_writable",
			Message: fmt.Sprintf("Output folder is not writable: %s", target),
		}
	}
	if !existingWithinAllowed {
		// Target is a not-yet-created allowed root whose parent lies outside allowed;
		// effective write/search access was verified without creating probe files outside allowed.
		return nil
	}
	probe, err := os.CreateTemp(existingDir, ".wgse-write-probe-*")
	if err != nil {
		return &RequestError{
			Status:  http.StatusForbidden,
			Code:    "output_not_writable",
			Message: fmt.Sprintf("Output folder is not writable: %s", target),
		}
	}
	probeName := probe.Name()
	_ = probe.Close()
	_ = os.Remove(probeName)
	return nil
}

func findExistingOutputDirectory(cleaned string) (string, error) {
	cur := cleaned
	for {
		info, err := os.Stat(cur)
		if err == nil {
			if !info.IsDir() {
				return "", &RequestError{
					Status:  http.StatusForbidden,
					Code:    "output_not_writable",
					Message: fmt.Sprintf("Output path is not a directory: %s", cleaned),
				}
			}
			return cur, nil
		}
		if !errors.Is(err, os.ErrNotExist) {
			return "", &RequestError{
				Status:  http.StatusForbidden,
				Code:    "output_not_writable",
				Message: fmt.Sprintf("Output folder is not writable: %s", cleaned),
			}
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return "", &RequestError{
				Status:  http.StatusForbidden,
				Code:    "output_not_writable",
				Message: fmt.Sprintf("Output folder is not writable: %s", cleaned),
			}
		}
		cur = parent
	}
}

// PreflightBusyError is returned when the shared preflight concurrency semaphore is saturated.
func PreflightBusyError() *RequestError {
	return &RequestError{
		Status:  http.StatusTooManyRequests,
		Code:    "busy",
		Message: "Too many concurrent preflight requests; try again shortly.",
	}
}

type limitedPreflightEvaluator struct {
	inner PreflightEvaluator
	sem   chan struct{}
}

type limitedLookupMixin struct {
	base    *limitedPreflightEvaluator
	lookups LookupEvaluator
}

type limitedQueryMixin struct {
	base    *limitedPreflightEvaluator
	queries ServerQueryEvaluator
}

type limitedWorkflowMixin struct {
	base     *limitedPreflightEvaluator
	workflow JobWorkflowEvaluator
}

func (m *limitedLookupMixin) ListLookups(ctx context.Context, pctx PreflightContext) ([]LookupSpec, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.lookups.ListLookups(ctx, pctx)
}

func (m *limitedLookupMixin) RunLookup(ctx context.Context, name string, args map[string]any, pctx PreflightContext) (map[string]any, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.lookups.RunLookup(ctx, name, args, pctx)
}

func (m *limitedQueryMixin) Capabilities(ctx context.Context, pctx PreflightContext) (*Capabilities, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.queries.Capabilities(ctx, pctx)
}

func (m *limitedQueryMixin) ListWorkingCopies(ctx context.Context, pctx PreflightContext) (*WorkingCopies, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.queries.ListWorkingCopies(ctx, pctx)
}

func (m *limitedQueryMixin) RemoveWorkingCopy(ctx context.Context, id string, pctx PreflightContext) (*WorkingCopyRemoved, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.queries.RemoveWorkingCopy(ctx, id, pctx)
}

func (m *limitedWorkflowMixin) JobCoverage(ctx context.Context, req JobCoverageRequest) (*CoverageOutcome, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.workflow.JobCoverage(ctx, req)
}

func (m *limitedWorkflowMixin) PrepareAnalysisBatch(ctx context.Context, body map[string]any, allowOnlineOnly bool, onlineOnlyDigest string, pctx PreflightContext) (*PreparedAnalysisBatch, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.workflow.PrepareAnalysisBatch(ctx, body, allowOnlineOnly, onlineOnlyDigest, pctx)
}

func (m *limitedWorkflowMixin) DescribeRerun(ctx context.Context, req RerunPlanRequest) (map[string]any, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.workflow.DescribeRerun(ctx, req)
}

func (m *limitedWorkflowMixin) PrepareRerun(ctx context.Context, req PrepareRerunRequest) (*PreparedSubmission, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.workflow.PrepareRerun(ctx, req)
}

func (m *limitedWorkflowMixin) PrepareAlternateOutput(ctx context.Context, req AlternateOutputRequest) (*AlternateOutputResult, error) {
	release, err := m.base.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return m.workflow.PrepareAlternateOutput(ctx, req)
}

// LimitPreflightEvaluator wraps inner with a shared non-blocking concurrency semaphore
// bounding catalog, estimate, prepare, lookup, server-query, and job-workflow calls across HTTP and MCP.
// Preserves LookupEvaluator, ServerQueryEvaluator, and JobWorkflowEvaluator when inner implements them.
func LimitPreflightEvaluator(inner PreflightEvaluator, maxConcurrent int) PreflightEvaluator {
	if inner == nil {
		return nil
	}
	if maxConcurrent <= 0 {
		maxConcurrent = DefaultMaxConcurrentPreflight
	}
	base := &limitedPreflightEvaluator{
		inner: inner,
		sem:   make(chan struct{}, maxConcurrent),
	}
	le, hasL := inner.(LookupEvaluator)
	qe, hasQ := inner.(ServerQueryEvaluator)
	we, hasW := inner.(JobWorkflowEvaluator)
	lm := &limitedLookupMixin{base: base, lookups: le}
	qm := &limitedQueryMixin{base: base, queries: qe}
	wm := &limitedWorkflowMixin{base: base, workflow: we}

	switch {
	case hasL && hasQ && hasW:
		return struct {
			*limitedPreflightEvaluator
			*limitedLookupMixin
			*limitedQueryMixin
			*limitedWorkflowMixin
		}{base, lm, qm, wm}
	case hasL && hasQ:
		return struct {
			*limitedPreflightEvaluator
			*limitedLookupMixin
			*limitedQueryMixin
		}{base, lm, qm}
	case hasL && hasW:
		return struct {
			*limitedPreflightEvaluator
			*limitedLookupMixin
			*limitedWorkflowMixin
		}{base, lm, wm}
	case hasQ && hasW:
		return struct {
			*limitedPreflightEvaluator
			*limitedQueryMixin
			*limitedWorkflowMixin
		}{base, qm, wm}
	case hasL:
		return struct {
			*limitedPreflightEvaluator
			*limitedLookupMixin
		}{base, lm}
	case hasQ:
		return struct {
			*limitedPreflightEvaluator
			*limitedQueryMixin
		}{base, qm}
	case hasW:
		return struct {
			*limitedPreflightEvaluator
			*limitedWorkflowMixin
		}{base, wm}
	default:
		return base
	}
}

func (l *limitedPreflightEvaluator) unwrapPreflight() (*limitedPreflightEvaluator, PreflightEvaluator) {
	return l, l.inner
}

func (l *limitedPreflightEvaluator) acquire() (func(), error) {
	select {
	case l.sem <- struct{}{}:
		return func() { <-l.sem }, nil
	default:
		return nil, PreflightBusyError()
	}
}

func (l *limitedPreflightEvaluator) ListOperations(ctx context.Context, pctx PreflightContext) ([]OperationSpec, error) {
	release, err := l.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return l.inner.ListOperations(ctx, pctx)
}

func (l *limitedPreflightEvaluator) DescribeOperation(ctx context.Context, opName string, pctx PreflightContext) (*OperationDescription, error) {
	release, err := l.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return l.inner.DescribeOperation(ctx, opName, pctx)
}

func (l *limitedPreflightEvaluator) Estimate(ctx context.Context, req EstimateRequest) (map[string]any, error) {
	release, err := l.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return l.inner.Estimate(ctx, req)
}

func (l *limitedPreflightEvaluator) PrepareSubmission(ctx context.Context, req PrepareRequest) (*PreparedSubmission, error) {
	release, err := l.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return l.inner.PrepareSubmission(ctx, req)
}

// PythonPreflightEvaluator delegates operation cataloging, resource estimation, domain
// bioinformatics preflight, and read-only lookups to the shipped Python wgsextract_cli.server
// modules over bounded stdin/stdout JSON without touching the jobs owner.guard lock.
type PythonPreflightEvaluator struct {
	Executable    string
	ResolvePython func() (executable string, extraEnv []string, err error)
	Args          []string
	Cwd           string
	Env           []string
	Timeout       time.Duration
	IdleTTL       time.Duration
	MaxConcurrent int

	semOnce                sync.Once
	sem                    chan struct{}
	testAfterHandshakeRead func(abortHandshake func()) // optional test seam invoked after reading handshake banner before stopping watcher
	opsCache               staticPreflightCache[[]OperationSpec]
	capsCache              staticPreflightCache[*Capabilities]
	openapiCache           staticPreflightCache[map[string]any]
	pool                   preflightWorkerPool
}

func (e *PythonPreflightEvaluator) acquireSlot() (func(), error) {
	e.semOnce.Do(func() {
		limit := e.MaxConcurrent
		if limit <= 0 {
			limit = DefaultMaxConcurrentPreflight
		}
		e.sem = make(chan struct{}, limit)
	})
	select {
	case e.sem <- struct{}{}:
		return func() { <-e.sem }, nil
	default:
		return nil, PreflightBusyError()
	}
}

type preflightBridgeRequest struct {
	Action             string              `json:"action"`
	ID                 string              `json:"id,omitempty"`
	JobID              string              `json:"job_id,omitempty"`
	Origin             *JobOrigin          `json:"origin,omitempty"`
	Op                 string              `json:"op,omitempty"`
	Name               string              `json:"name,omitempty"`
	Params             map[string]any      `json:"params,omitempty"`
	Args               map[string]any      `json:"args,omitempty"`
	Query              map[string][]string `json:"query,omitempty"`
	Body               map[string]any      `json:"body,omitempty"`
	Job                map[string]any      `json:"job,omitempty"`
	BinsIdentity       *ArtifactIdentity   `json:"bins_identity,omitempty"`
	Outdir             string              `json:"outdir,omitempty"`
	Check              bool                `json:"check,omitempty"`
	Review             bool                `json:"review,omitempty"`
	Resume             bool                `json:"resume,omitempty"`
	Offline            bool                `json:"offline,omitempty"`
	Download           bool                `json:"download,omitempty"`
	Network            string              `json:"network,omitempty"`
	Plan               string              `json:"plan,omitempty"`
	AllowLargeDownload bool                `json:"allow_large_download,omitempty"`
	ReadOnly           bool                `json:"read_only,omitempty"`
	Rerun              bool                `json:"rerun,omitempty"`
	CheckDependencies  bool                `json:"check_dependencies,omitempty"`
	CallerChecks       bool                `json:"caller_checks,omitempty"`
	AllowOnlineOnly    bool                `json:"allow_online_only,omitempty"`
	OnlineOnlyDigest   string              `json:"online_only_digest,omitempty"`
	Path               string              `json:"path,omitempty"`
	Layout             string              `json:"layout,omitempty"`
	OriginMode         string              `json:"origin_mode,omitempty"`
	Depth              string              `json:"depth,omitempty"`
	MyGenomesRoot      string              `json:"mygenomes_root,omitempty"`
	ScanRoots          []string            `json:"scan_roots,omitempty"`
	RegistryOrigins    map[string]string   `json:"registry_origins,omitempty"`
	ImportPlan         map[string]any      `json:"-"`
	Retained           bool                `json:"retained,omitempty"`
	Context            PreflightContext    `json:"context"`
}

type preflightBridgeError struct {
	AdmittedFolder *AdmittedFolderFailure `json:"admitted_folder,omitempty"`
	Status         int                    `json:"status"`
	Code           string                 `json:"code"`
	Message        string                 `json:"message"`
	OnlineOnly     *OnlineOnlyDisclosure  `json:"online_only,omitempty"`
}

type preflightBridgeResponse struct {
	OK    bool                  `json:"ok"`
	Data  json.RawMessage       `json:"data,omitempty"`
	Error *preflightBridgeError `json:"error,omitempty"`
}

// ListOperations delegates operation catalog discovery to Python operations(),
// memoized per resolved runtime identity with in-flight coalescing.
func (e *PythonPreflightEvaluator) ListOperations(ctx context.Context, pctx PreflightContext) ([]OperationSpec, error) {
	if pctx.Allowed != nil {
		if err := ValidateAllowedRoots(pctx.Allowed); err != nil {
			return nil, err
		}
	}
	if e.pool.isClosed() {
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
	}
	rt, err := e.resolvePreflightRuntime(ctx, nil)
	if err != nil {
		return nil, err
	}
	clonedCtx := pctx.Clone()
	return e.opsCache.getOrFetch(ctx, rt.staticKey, func(fetchCtx context.Context) ([]OperationSpec, error) {
		raw, err := e.invokeWithRuntime(fetchCtx, preflightBridgeRequest{
			Action:  preflightActionListOps,
			Context: clonedCtx,
		}, clonedCtx, invokeOptions{}, &rt)
		if err != nil {
			return nil, err
		}
		var out []OperationSpec
		if err := json.Unmarshal(raw, &out); err != nil {
			return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid operation catalog response from preflight."}
		}
		if out == nil {
			out = []OperationSpec{}
		}
		return out, nil
	}, cloneOperationSpecs)
}

// DescribeOperation delegates GET /v1/ops/{op} schema description to Python.
func (e *PythonPreflightEvaluator) DescribeOperation(ctx context.Context, opName string, pctx PreflightContext) (*OperationDescription, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionDescribeOp,
		Op:      opName,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	out, err := parseOperationDescription(raw)
	if err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid operation description response from preflight."}
	}
	return out, nil
}

// Estimate delegates POST /v1/estimate to Python preflight.estimate().
// OpenAPI returns the server OpenAPI 3.1 document from plan_helper, cached per resolved runtime identity.
func (e *PythonPreflightEvaluator) OpenAPI(ctx context.Context) (map[string]any, error) {
	if e.pool.isClosed() {
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
	}
	rt, err := e.resolvePreflightRuntime(ctx, nil)
	if err != nil {
		return nil, err
	}
	return e.openapiCache.getOrFetch(ctx, rt.staticKey, func(fetchCtx context.Context) (map[string]any, error) {
		raw, err := e.invokeWithRuntime(fetchCtx, preflightBridgeRequest{Action: preflightActionOpenAPI}, PreflightContext{}, invokeOptions{}, &rt)
		if err != nil {
			return nil, err
		}
		var doc map[string]any
		if err := json.Unmarshal(raw, &doc); err != nil || doc == nil {
			return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid openapi response from preflight."}
		}
		return doc, nil
	}, cloneMap)
}

func (e *PythonPreflightEvaluator) Estimate(ctx context.Context, req EstimateRequest) (map[string]any, error) {
	params := req.Params
	if params == nil {
		params = map[string]any{}
	}
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:            preflightActionEstimate,
		Op:                req.Op,
		Params:            params,
		JobID:             req.JobID,
		Origin:            req.Origin,
		CheckDependencies: req.CheckDependencies,
		CallerChecks:      req.CallerChecks,
		Rerun:             req.Rerun,
		Context:           req.Context,
	})
	if err != nil {
		return nil, err
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid estimate response from preflight."}
	}
	if err := decodeEstimateDisks(raw, out); err != nil {
		return nil, err
	}
	return out, nil
}

// PrepareSubmission delegates job_paths.prepare_submission() to Python without acquiring owner.guard.
func (e *PythonPreflightEvaluator) PrepareSubmission(ctx context.Context, req PrepareRequest) (*PreparedSubmission, error) {
	params := req.Params
	if params == nil {
		params = map[string]any{}
	}
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:           preflightActionPrepare,
		Op:               req.Op,
		Params:           params,
		JobID:            req.JobID,
		Origin:           req.Origin,
		ReadOnly:         req.ReadOnly,
		Rerun:            req.Rerun,
		AllowOnlineOnly:  req.AllowOnlineOnly,
		OnlineOnlyDigest: req.OnlineOnlyDigest,
		Context:          req.Context,
	})
	if err != nil {
		return nil, err
	}
	var out PreparedSubmission
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid prepared submission response from preflight."}
	}
	if out.Params == nil {
		out.Params = map[string]any{}
	}
	return &out, nil
}

// ListLookups delegates read-only lookup tool metadata to Python queries.QUERIES.
func (e *PythonPreflightEvaluator) ListLookups(ctx context.Context, pctx PreflightContext) ([]LookupSpec, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionListLookups,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	var out []LookupSpec
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid lookups response from preflight."}
	}
	if out == nil {
		out = []LookupSpec{}
	}
	return out, nil
}

// RunLookup delegates a read-only server lookup (read_manifest, query_variants, report_section) to Python.
func (e *PythonPreflightEvaluator) RunLookup(ctx context.Context, name string, args map[string]any, pctx PreflightContext) (map[string]any, error) {
	if args == nil {
		args = map[string]any{}
	}
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionLookup,
		Name:    name,
		Args:    args,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid lookup result from preflight."}
	}
	return out, nil
}

// RunLookupQuery delegates an HTTP query-string read-only lookup to Python's from_query_string().
func (e *PythonPreflightEvaluator) RunLookupQuery(ctx context.Context, name string, query map[string][]string, pctx PreflightContext) (map[string]any, error) {
	if query == nil {
		query = map[string][]string{}
	}
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionLookup,
		Name:    name,
		Query:   query,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid lookup result from preflight."}
	}
	return out, nil
}

// Capabilities delegates GET /v1/system host capability inspection to Python
// preflight.capabilities(), memoized per resolved runtime identity.
func (e *PythonPreflightEvaluator) Capabilities(ctx context.Context, pctx PreflightContext) (*Capabilities, error) {
	if pctx.Allowed != nil {
		if err := ValidateAllowedRoots(pctx.Allowed); err != nil {
			return nil, err
		}
	}
	if e.pool.isClosed() {
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
	}
	rt, err := e.resolvePreflightRuntime(ctx, nil)
	if err != nil {
		return nil, err
	}
	clonedCtx := pctx.Clone()
	return e.capsCache.getOrFetch(ctx, rt.staticKey, func(fetchCtx context.Context) (*Capabilities, error) {
		raw, err := e.invokeWithRuntime(fetchCtx, preflightBridgeRequest{
			Action:  preflightActionCapabilities,
			Context: clonedCtx,
		}, clonedCtx, invokeOptions{}, &rt)
		if err != nil {
			return nil, err
		}
		return parseCapabilitiesResponse(raw)
	}, cloneCapabilities)
}

// ListWorkingCopies delegates GET /v1/working-copies to Python working_copies.inventory().
func (e *PythonPreflightEvaluator) ListWorkingCopies(ctx context.Context, pctx PreflightContext) (*WorkingCopies, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionListWorkingCopies,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	return parseWorkingCopiesResponse(raw)
}

// RemoveWorkingCopy delegates DELETE /v1/working-copies/{id} to Python working_copies.remove().
func (e *PythonPreflightEvaluator) RemoveWorkingCopy(ctx context.Context, id string, pctx PreflightContext) (*WorkingCopyRemoved, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionRemoveWorkingCopy,
		ID:      id,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	return parseWorkingCopyRemovedResponse(raw)
}

// JobCoverage delegates GET /v1/jobs/{id}/coverage verification and band parsing to Python.
func (e *PythonPreflightEvaluator) JobCoverage(ctx context.Context, req JobCoverageRequest) (*CoverageOutcome, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:       preflightActionJobCoverage,
		Job:          req.Job,
		BinsIdentity: req.BinsIdentity,
		Context:      req.Context,
	})
	if err != nil {
		return nil, err
	}
	out, err := parseCoverageOutcome(raw)
	if err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid coverage response from preflight."}
	}
	return out, nil
}

// PrepareAnalysisBatch delegates POST /v1/jobs/analysis-batch validation and union approval computation to Python.
func (e *PythonPreflightEvaluator) PrepareAnalysisBatch(
	ctx context.Context,
	body map[string]any,
	allowOnlineOnly bool,
	onlineOnlyDigest string,
	pctx PreflightContext,
) (*PreparedAnalysisBatch, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:           preflightActionPrepareAnalysisBatch,
		Body:             body,
		AllowOnlineOnly:  allowOnlineOnly,
		OnlineOnlyDigest: onlineOnlyDigest,
		Context:          pctx,
	})
	if err != nil {
		return nil, err
	}
	var out PreparedAnalysisBatch
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid analysis-batch response from preflight."}
	}
	for i := range out.Members {
		if out.Members[i].Params == nil {
			out.Members[i].Params = map[string]any{}
		}
	}
	return &out, nil
}

// DescribeRerun delegates GET /v1/jobs/{id}/rerun plan computation to Python job_rerun_plan.describe_rerun().
func (e *PythonPreflightEvaluator) DescribeRerun(ctx context.Context, req RerunPlanRequest) (map[string]any, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:           preflightActionDescribeRerun,
		Job:              req.Job,
		Review:           req.Review,
		AllowOnlineOnly:  req.AllowOnlineOnly,
		OnlineOnlyDigest: req.OnlineOnlyDigest,
		Context:          req.Context,
	})
	if err != nil {
		return nil, err
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid rerun plan response from preflight."}
	}
	return out, nil
}

// PrepareRerun delegates guarded rerun parameter preparation to Python without calling JobManager.
func (e *PythonPreflightEvaluator) PrepareRerun(ctx context.Context, req PrepareRerunRequest) (*PreparedSubmission, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:             preflightActionPrepareRerun,
		Job:                req.Job,
		JobID:              req.JobID,
		Resume:             req.Resume,
		Offline:            req.Offline,
		Download:           req.Download,
		Network:            req.Network,
		Plan:               req.Plan,
		AllowLargeDownload: req.AllowLargeDownload,
		AllowOnlineOnly:    req.AllowOnlineOnly,
		OnlineOnlyDigest:   req.OnlineOnlyDigest,
		Context:            req.Context,
	})
	if err != nil {
		return nil, err
	}
	var out PreparedSubmission
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid prepared rerun response from preflight."}
	}
	if out.Params == nil {
		out.Params = map[string]any{}
	}
	return &out, nil
}

// PrepareAlternateOutput delegates POST /v1/jobs/{id}/alternate-output checks and offline submission prep to Python.
func (e *PythonPreflightEvaluator) PrepareAlternateOutput(ctx context.Context, req AlternateOutputRequest) (*AlternateOutputResult, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:           preflightActionPrepareAlternateOutput,
		Job:              req.Job,
		Outdir:           req.Outdir,
		Check:            req.Check,
		AllowOnlineOnly:  req.AllowOnlineOnly,
		OnlineOnlyDigest: req.OnlineOnlyDigest,
		Context:          req.Context,
	})
	if err != nil {
		return nil, err
	}
	return parseAlternateOutputResponse(raw)
}

func parseAlternateOutputResponse(raw []byte) (*AlternateOutputResult, error) {
	var out AlternateOutputResult
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid alternate-output response from preflight."}
	}
	if out.Estimate != nil {
		// Mirror the wrapper's case-insensitive field matching and map merging
		// so validation sees exactly the disk array retained in out.Estimate.
		var fields struct {
			Estimate map[string]json.RawMessage `json:"estimate"`
		}
		if err := json.Unmarshal(raw, &fields); err != nil {
			return nil, err
		}
		if err := decodeEstimateDiskValue(fields.Estimate["disk"], out.Estimate); err != nil {
			return nil, err
		}
	}
	if out.Submission != nil && out.Submission.Params == nil {
		out.Submission.Params = map[string]any{}
	}
	return &out, nil
}

// PreparePublicDownload delegates POST /v1/{data,ref}/downloads review and consented submission prep to Python.
func (e *PythonPreflightEvaluator) PreparePublicDownload(
	ctx context.Context,
	body map[string]any,
	jobID string,
	pctx PreflightContext,
) (*PublicDownloadResult, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  preflightActionPreparePublicDownload,
		Body:    body,
		JobID:   jobID,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	var out PublicDownloadResult
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid public download response from preflight."}
	}
	if out.Submission != nil && out.Submission.Params == nil {
		out.Submission.Params = map[string]any{}
	}
	return &out, nil
}

// ResolvePythonRuntime returns the effective Python executable, base environment,
// and working directory configured on the evaluator (falling back to ResolvePython
// and the platform default interpreter name when Executable is empty).
func (e *PythonPreflightEvaluator) ResolvePythonRuntime() (executable string, env []string, cwd string, err error) {
	if e != nil {
		executable = strings.TrimSpace(e.Executable)
		env = e.Env
		cwd = e.Cwd
		if executable == "" && e.ResolvePython != nil {
			resolvedExe, resolvedEnv, resolveErr := e.ResolvePython()
			if resolveErr != nil {
				return "", nil, "", resolveErr
			}
			if strings.TrimSpace(resolvedExe) != "" {
				executable = strings.TrimSpace(resolvedExe)
				if env == nil && resolvedEnv != nil {
					env = resolvedEnv
				}
			}
		}
	}
	if executable == "" {
		if runtime.GOOS == "windows" {
			executable = "python"
		} else {
			executable = "python3"
		}
	}
	return executable, env, cwd, nil
}

// PythonExecutable returns the configured Python executable path (defaulting to
// python3/python for an absent runtime, empty when Setup must repair activation).
func (e *PythonPreflightEvaluator) PythonExecutable() string {
	exe, _, _, _ := e.ResolvePythonRuntime()
	return exe
}

// LibraryScanQuick delegates a synchronous bounded quick folder scan to plan_helper.py.
func (e *PythonPreflightEvaluator) LibraryScanQuick(ctx context.Context, req LibraryScanRequest) (*LibraryScanQuickResult, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:          preflightActionLibraryScan,
		Path:            req.Path,
		Layout:          req.Layout,
		OriginMode:      req.OriginMode,
		Depth:           req.Depth,
		MyGenomesRoot:   req.MyGenomesRoot,
		ScanRoots:       req.ScanRoots,
		RegistryOrigins: req.RegistryOrigins,
		Context:         req.Context,
	})
	if err != nil {
		return nil, err
	}
	invalid := &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid library scan response from preflight."}
	fields, err := scanObject(raw)
	if err != nil {
		return nil, invalid
	}
	plan, err := DecodeLibraryScanPlan(fields["plan"])
	if err != nil {
		return nil, invalid
	}
	progress, err := DecodeLibraryScanProgress(fields["progress"])
	if err != nil {
		return nil, invalid
	}
	return &LibraryScanQuickResult{Plan: plan, Progress: *progress}, nil
}

// LibraryScanValidate synchronously validates a deep scan's path and options before starting background work.
func (e *PythonPreflightEvaluator) LibraryScanValidate(ctx context.Context, req LibraryScanRequest) error {
	_, err := e.invoke(ctx, preflightBridgeRequest{
		Action:          preflightActionLibraryScanValidate,
		Path:            req.Path,
		Layout:          req.Layout,
		OriginMode:      req.OriginMode,
		Depth:           req.Depth,
		MyGenomesRoot:   req.MyGenomesRoot,
		ScanRoots:       req.ScanRoots,
		RegistryOrigins: req.RegistryOrigins,
		Context:         req.Context,
	})
	return err
}

// LibraryImport delegates validated scan-plan import to plan_helper.py.
// Uses --library-import so retained imports up to 50,000 files are not blocked by
// the 4 MiB default preflight stdin cap.
func (e *PythonPreflightEvaluator) LibraryImport(ctx context.Context, req LibraryImportRequest) ([]LibraryImportItem, error) {
	payload := map[string]any{
		"action":           preflightActionLibraryImport,
		"plan":             req.Plan,
		"retained":         req.Retained,
		"mygenomes_root":   req.MyGenomesRoot,
		"scan_roots":       req.ScanRoots,
		"registry_origins": req.RegistryOrigins,
		"context":          req.Context,
	}
	raw, err := e.invokeAnyWithOptions(ctx, payload, req.Context, invokeOptions{
		extraArgs:  []string{"--library-import"},
		maxStdout:  maxLibraryImportStdoutBytes,
		minTimeout: defaultLibraryImportTimeout,
	})
	if err != nil {
		return nil, err
	}
	invalid := &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid library import response from preflight."}
	fields, err := scanObject(raw)
	if err != nil {
		return nil, invalid
	}
	imported, err := decodeLibraryImportItems(fields["imported"])
	if err != nil {
		return nil, invalid
	}
	return imported, nil
}

type invokeOptions struct {
	extraArgs  []string
	maxStdout  int
	minTimeout time.Duration
}

func (e *PythonPreflightEvaluator) invoke(ctx context.Context, req preflightBridgeRequest) (json.RawMessage, error) {
	return e.invokeAnyWithOptions(ctx, req, req.Context, invokeOptions{})
}

func (e *PythonPreflightEvaluator) invokeAnyWithOptions(ctx context.Context, req any, pctx PreflightContext, iopts invokeOptions) (json.RawMessage, error) {
	return e.invokeWithRuntime(ctx, req, pctx, iopts, nil)
}

func (e *PythonPreflightEvaluator) invokeWithRuntime(
	ctx context.Context,
	req any,
	pctx PreflightContext,
	iopts invokeOptions,
	preResolved *resolvedPreflightRuntime,
) (json.RawMessage, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if pctx.Allowed != nil {
		if err := ValidateAllowedRoots(pctx.Allowed); err != nil {
			return nil, err
		}
	}
	release, err := e.acquireSlot()
	if err != nil {
		return nil, err
	}
	defer release()

	timeout := e.Timeout
	if timeout <= 0 {
		timeout = DefaultPreflightTimeout
		if iopts.minTimeout > timeout {
			timeout = iopts.minTimeout
		}
	}
	maxStdout := iopts.maxStdout
	if maxStdout <= 0 {
		maxStdout = maxPreflightStdoutBytes
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	var rt resolvedPreflightRuntime
	if preResolved != nil {
		rt = *preResolved
	} else {
		var rerr error
		rt, rerr = e.resolvePreflightRuntime(ctx, iopts.extraArgs)
		if rerr != nil {
			return nil, rerr
		}
	}

	payload, err := json.Marshal(req)
	if err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not encode preflight request."}
	}
	payload = append(payload, '\n')

	if rt.useWarmPool {
		if e.IdleTTL > 0 {
			e.pool.setIdleTTL(e.IdleTTL)
		}
		action := ""
		if br, ok := req.(preflightBridgeRequest); ok {
			action = br.Action
		} else if m, ok := req.(map[string]any); ok {
			if s, ok := m["action"].(string); ok {
				action = s
			}
		}
		data, werr := e.invokeWarmWithIdentity(runCtx, rt.executable, rt.args, rt.cwd, rt.bridgeEnv, rt.exeIdentity, action, payload, maxStdout)
		if !errors.Is(werr, errServeUnsupported) && !errors.Is(werr, errWarmFallbackOneShot) {
			return data, werr
		}
		if e.pool.isClosed() {
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
		}
	}

	res, startErr := RunHardenedPython(runCtx, PythonRunOptions{
		Executable:     rt.executable,
		Args:           rt.args,
		Cwd:            rt.cwd,
		Env:            rt.effectiveEnv,
		Stdin:          payload,
		MaxStdoutBytes: maxStdout,
		MaxStderrBytes: maxPreflightStderrBytes,
	})
	if startErr != nil {
		if runCtx.Err() != nil {
			if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
				return nil, &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
			}
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "cancelled", Message: "Operation preflight was cancelled."}
		}
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "preflight_unavailable",
			Message: fmt.Sprintf("Could not start Python preflight: %v", startErr),
		}
	}

	if res.StdoutTruncated {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Preflight response exceeded size limit."}
	}
	if runCtx.Err() != nil {
		if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			return nil, &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
		}
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "cancelled", Message: "Operation preflight was cancelled."}
	}
	if res.StdoutErr != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not read preflight response."}
	}
	if res.TerminateErr != nil {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "preflight_unavailable",
			Message: "Python preflight failed to terminate cleanly.",
		}
	}

	stdoutBuf := res.Stdout
	stderrBuf := res.Stderr
	waitErr := res.WaitErr

	var resp preflightBridgeResponse
	if err := json.Unmarshal(bytes.TrimSpace(stdoutBuf), &resp); err != nil {
		detail := strings.TrimSpace(jobserver.ScrubToken(string(stderrBuf)))
		if detail != "" && len(detail) > 256 {
			detail = detail[:256]
		}
		if waitErr != nil && detail != "" {
			return nil, &RequestError{
				Status:  http.StatusServiceUnavailable,
				Code:    "preflight_unavailable",
				Message: fmt.Sprintf("Python preflight failed: %s", detail),
			}
		}
		return nil, &RequestError{
			Status:  http.StatusInternalServerError,
			Code:    "internal",
			Message: "Python preflight returned malformed JSON.",
		}
	}

	if !resp.OK {
		if resp.Error == nil {
			return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Preflight refused the request."}
		}
		status := resp.Error.Status
		if status < 400 || status > 599 {
			status = http.StatusInternalServerError
		}
		code := resp.Error.Code
		if code == "" {
			code = "internal"
		}
		return nil, &RequestError{
			Status:         status,
			Code:           code,
			Message:        resp.Error.Message,
			OnlineOnly:     resp.Error.OnlineOnly.Clone(),
			AdmittedFolder: resp.Error.AdmittedFolder,
		}
	}
	return resp.Data, nil
}

func scrubBridgeEnv(custom []string) []string {
	base := custom
	if base == nil {
		base = os.Environ()
	}
	out := make([]string, 0, len(base))
	for _, kv := range base {
		k, _, _ := strings.Cut(kv, "=")
		if strings.HasPrefix(strings.ToUpper(k), "GFC_") {
			continue
		}
		out = append(out, kv)
	}
	return out
}

// PythonBridgeEnv scrubs daemon-internal GFC_* credentials and, when executable
// is an explicit path (such as a Pixi/conda/venv Python binary), prepends its
// absolute environment bin directories to PATH so bundled CLI tools like samtools and
// bcftools are discovered even when wgsextractd was started outside that env.
func PythonBridgeEnv(custom []string, executable string) []string {
	return pythonBridgeEnvWithDir(custom, executable, "")
}

func pythonBridgeEnv(custom []string, executable string) []string {
	return PythonBridgeEnv(custom, executable)
}

func pythonBridgeEnvWithDir(custom []string, executable, launchDir string) []string {
	out := scrubBridgeEnv(custom)
	dirs := pythonEnvBinDirs(executable, launchDir)
	if len(dirs) == 0 {
		return out
	}

	pathIdx := -1
	pathKey := "PATH"
	existingVal := ""
	for i, kv := range out {
		k, v, ok := strings.Cut(kv, "=")
		if !ok {
			continue
		}
		if (runtime.GOOS == "windows" && strings.EqualFold(k, "PATH")) || k == "PATH" {
			pathIdx = i
			pathKey = k
			existingVal = v
			break
		}
	}

	normKey := func(p string) string {
		cleaned := filepath.Clean(p)
		if runtime.GOOS == "windows" {
			return strings.ToLower(cleaned)
		}
		return cleaned
	}

	existingEntries := filepath.SplitList(existingVal)
	dirSet := make(map[string]struct{}, len(dirs))
	rebuilt := make([]string, 0, len(dirs)+len(existingEntries))
	for _, dir := range dirs {
		k := normKey(dir)
		if _, dup := dirSet[k]; dup {
			continue
		}
		dirSet[k] = struct{}{}
		rebuilt = append(rebuilt, dir)
	}
	for _, entry := range existingEntries {
		if entry != "" {
			if _, promoted := dirSet[normKey(entry)]; promoted {
				continue
			}
		}
		rebuilt = append(rebuilt, entry)
	}

	sep := string(os.PathListSeparator)
	newVal := strings.Join(rebuilt, sep)
	if pathIdx >= 0 {
		out[pathIdx] = pathKey + "=" + newVal
	} else {
		out = append(out, pathKey+"="+newVal)
	}
	return out
}

func pythonEnvBinDirs(executable, launchDir string) []string {
	if executable == "" {
		return nil
	}
	if !filepath.IsAbs(executable) && !strings.ContainsAny(executable, `/\`) {
		return nil
	}
	resolvedExec := executable
	if !filepath.IsAbs(resolvedExec) {
		if launchDir != "" {
			absLaunch, err := filepath.Abs(launchDir)
			if err != nil {
				return nil
			}
			resolvedExec = filepath.Join(absLaunch, resolvedExec)
		} else {
			absExec, err := filepath.Abs(resolvedExec)
			if err != nil {
				return nil
			}
			resolvedExec = absExec
		}
	}
	dir := filepath.Clean(filepath.Dir(resolvedExec))
	if dir == "" || !filepath.IsAbs(dir) {
		return nil
	}
	candidates := []string{dir}
	if runtime.GOOS == "windows" {
		base := strings.ToLower(filepath.Base(dir))
		if base == "scripts" || base == "bin" {
			parent := filepath.Dir(dir)
			candidates = append(candidates, parent, filepath.Join(parent, "Library", "bin"))
		} else {
			candidates = append(candidates, filepath.Join(dir, "Scripts"), filepath.Join(dir, "Library", "bin"))
		}
	}
	sep := string(os.PathListSeparator)
	out := make([]string, 0, len(candidates))
	for _, cand := range candidates {
		cand = filepath.Clean(cand)
		if cand == "" || !filepath.IsAbs(cand) || strings.Contains(cand, sep) || strings.ContainsRune(cand, 0) {
			continue
		}
		if info, err := os.Stat(cand); err == nil && info.IsDir() {
			out = append(out, cand)
		}
	}
	return out
}
