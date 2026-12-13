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
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
	"unicode/utf16"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	// UnconfirmedReferencePrefix matches UNCONFIRMED_REFERENCE in online_only_approval.py.
	UnconfirmedReferencePrefix = "reference-unconfirmed:"
	// DefaultPreflightTimeout bounds a single Python preflight delegation call.
	DefaultPreflightTimeout = 30 * time.Second
	// DefaultMaxConcurrentPreflight bounds simultaneous preflight/catalog/estimate/lookup evaluations.
	DefaultMaxConcurrentPreflight = 8
	maxPreflightStdoutBytes       = 16 << 20 // 16 MiB
	maxPreflightStderrBytes       = 64 << 10 // 64 KiB
)

// PreflightContext carries authorization and path-scope settings for preflight and catalog queries.
// Allowed preserves nil (unrestricted) vs non-nil empty []string{} (deny all) across JSON encoding.
type PreflightContext struct {
	Allowed               []string       `json:"allowed"`
	AllowDestructive      bool           `json:"allow_destructive"`
	AllowReferenceRemoval bool           `json:"allow_reference_removal"`
	ConfigPath            string         `json:"config_path,omitempty"`
	DefaultOutdir         string         `json:"default_outdir,omitempty"`
	CatalogRoot           string         `json:"catalog_root,omitempty"`
	JobsDir               string         `json:"jobs_dir,omitempty"`
	Network               string         `json:"network,omitempty"`
	AllowLargeDownload    bool           `json:"allow_large_download,omitempty"`
	WorkingCopyOverrides  map[string]any `json:"working_copy_overrides,omitempty"`
	Local                 bool           `json:"local,omitempty"`
}

// Clone returns a defensive copy of pctx preserving nil vs non-nil empty Allowed.
func (pctx PreflightContext) Clone() PreflightContext {
	cp := pctx
	if pctx.Allowed != nil {
		cp.Allowed = make([]string, len(pctx.Allowed))
		copy(cp.Allowed, pctx.Allowed)
	}
	cp.WorkingCopyOverrides = cloneMap(pctx.WorkingCopyOverrides)
	return cp
}

// OperationSummary matches OperationSummary in src/wgsextract_cli/server/transport.py.
type OperationSummary struct {
	Op            string `json:"op"`
	Kind          Kind   `json:"kind"`
	Summary       string `json:"summary"`
	Certification string `json:"certification"`
	Destructive   bool   `json:"destructive,omitempty"`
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
	CheckDependencies bool             `json:"check_dependencies"`
	CallerChecks      bool             `json:"caller_checks"`
	Rerun             bool             `json:"rerun,omitempty"`
	Context           PreflightContext `json:"context"`
}

// PrepareRequest carries inputs for preparing a job submission before Manager.Submit.
type PrepareRequest struct {
	Op               string           `json:"op"`
	Params           map[string]any   `json:"params"`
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
	DescribeOperation(ctx context.Context, opName string, pctx PreflightContext) (map[string]any, error)
	Estimate(ctx context.Context, req EstimateRequest) (map[string]any, error)
	PrepareSubmission(ctx context.Context, req PrepareRequest) (*PreparedSubmission, error)
}

// LookupEvaluator is an optional interface implemented alongside PreflightEvaluator
// to expose read-only server lookups (read_manifest, query_variants, report_section) to MCP.
type LookupEvaluator interface {
	ListLookups(ctx context.Context, pctx PreflightContext) ([]LookupSpec, error)
	RunLookup(ctx context.Context, name string, args map[string]any, pctx PreflightContext) (map[string]any, error)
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
	if IsGuardedRemovalOrReceiptOp(sub.Op) {
		return nil, &RequestError{
			Status:  http.StatusNotImplemented,
			Code:    "not_supported",
			Message: fmt.Sprintf("Guarded operation %q is not yet available in native job-manager mode.", sub.Op),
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
	if sub.Diagnostic != nil && strings.EqualFold(sub.Diagnostic.Severity, "error") {
		code := sub.Diagnostic.Code
		if code == "" {
			code = "usage"
		}
		return nil, &RequestError{
			Status:  http.StatusBadRequest,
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
		if err := validateSubmissionPathsAllowed(sub, pctx.Allowed); err != nil {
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

	code := "reference_unconfirmed"
	if len(files) > 0 {
		code = "file_online_only"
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
		Status:  http.StatusConflict,
		Code:    code,
		Message: msg,
		OnlineOnly: &OnlineOnlyDisclosure{
			Files:      files,
			References: refs,
			Digest:     expectedDigest,
		},
	}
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

func validateSubmissionPathsAllowed(sub *PreparedSubmission, allowed []string) error {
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
	for key, val := range sub.Params {
		_, isPathField := knownPathParamFields[key]
		_, isRefField := refLikeParamFields[key]
		if !isPathField && !isRefField {
			continue
		}
		switch typed := val.(type) {
		case string:
			if typed == "" {
				continue
			}
			if isRefField && !filepath.IsAbs(typed) && !strings.ContainsAny(typed, `/\`) {
				continue
			}
			if err := checkPathAllowed(key, typed, allowed); err != nil {
				return err
			}
		case []string:
			for _, item := range typed {
				if item == "" {
					continue
				}
				if err := checkPathAllowed(key, item, allowed); err != nil {
					return err
				}
			}
		case []any:
			for _, rawItem := range typed {
				item, ok := rawItem.(string)
				if !ok || item == "" {
					continue
				}
				if err := checkPathAllowed(key, item, allowed); err != nil {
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
	if allowed != nil {
		resolved, rerr := filepath.EvalSymlinks(existingDir)
		if rerr != nil || !isPathWithinAllowed(filepath.Clean(resolved), allowed) {
			return &RequestError{
				Status:  http.StatusForbidden,
				Code:    "path_not_allowed",
				Message: fmt.Sprintf("Output folder %s resolves outside allowed folders.", target),
			}
		}
	}
	if runtime.GOOS != "windows" && os.Geteuid() == 0 {
		if info, serr := os.Stat(existingDir); serr == nil && info.Mode().Perm()&0o222 == 0 {
			return &RequestError{
				Status:  http.StatusForbidden,
				Code:    "output_not_writable",
				Message: fmt.Sprintf("Output folder is not writable: %s", target),
			}
		}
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

type limitedPreflightLookupEvaluator struct {
	*limitedPreflightEvaluator
	lookups LookupEvaluator
}

// LimitPreflightEvaluator wraps inner with a shared non-blocking concurrency semaphore
// bounding catalog, estimate, prepare, and lookup calls across HTTP and MCP.
// Preserves LookupEvaluator if inner implements it.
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
	if le, ok := inner.(LookupEvaluator); ok {
		return &limitedPreflightLookupEvaluator{
			limitedPreflightEvaluator: base,
			lookups:                   le,
		}
	}
	return base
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

func (l *limitedPreflightEvaluator) DescribeOperation(ctx context.Context, opName string, pctx PreflightContext) (map[string]any, error) {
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

func (l *limitedPreflightLookupEvaluator) ListLookups(ctx context.Context, pctx PreflightContext) ([]LookupSpec, error) {
	release, err := l.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return l.lookups.ListLookups(ctx, pctx)
}

func (l *limitedPreflightLookupEvaluator) RunLookup(ctx context.Context, name string, args map[string]any, pctx PreflightContext) (map[string]any, error) {
	release, err := l.acquire()
	if err != nil {
		return nil, err
	}
	defer release()
	return l.lookups.RunLookup(ctx, name, args, pctx)
}

// PythonPreflightEvaluator delegates operation cataloging, resource estimation, domain
// bioinformatics preflight, and read-only lookups to the shipped Python wgsextract_cli.server
// modules over bounded stdin/stdout JSON without touching the jobs owner.guard lock.
type PythonPreflightEvaluator struct {
	Executable    string
	Args          []string
	Cwd           string
	Env           []string
	Timeout       time.Duration
	MaxConcurrent int

	semOnce sync.Once
	sem     chan struct{}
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
	Action            string           `json:"action"`
	Op                string           `json:"op,omitempty"`
	Name              string           `json:"name,omitempty"`
	Params            map[string]any   `json:"params"`
	Args              map[string]any   `json:"args"`
	ReadOnly          bool             `json:"read_only,omitempty"`
	Rerun             bool             `json:"rerun,omitempty"`
	CheckDependencies bool             `json:"check_dependencies,omitempty"`
	CallerChecks      bool             `json:"caller_checks,omitempty"`
	AllowOnlineOnly   bool             `json:"allow_online_only,omitempty"`
	OnlineOnlyDigest  string           `json:"online_only_digest,omitempty"`
	Context           PreflightContext `json:"context"`
}

type preflightBridgeError struct {
	Status     int                   `json:"status"`
	Code       string                `json:"code"`
	Message    string                `json:"message"`
	OnlineOnly *OnlineOnlyDisclosure `json:"online_only,omitempty"`
}

type preflightBridgeResponse struct {
	OK    bool                  `json:"ok"`
	Data  json.RawMessage       `json:"data,omitempty"`
	Error *preflightBridgeError `json:"error,omitempty"`
}

// ListOperations delegates operation catalog discovery to Python operations().
func (e *PythonPreflightEvaluator) ListOperations(ctx context.Context, pctx PreflightContext) ([]OperationSpec, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  "list_ops",
		Context: pctx,
	})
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
}

// DescribeOperation delegates GET /v1/ops/{op} schema description to Python.
func (e *PythonPreflightEvaluator) DescribeOperation(ctx context.Context, opName string, pctx PreflightContext) (map[string]any, error) {
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:  "describe_op",
		Op:      opName,
		Context: pctx,
	})
	if err != nil {
		return nil, err
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil || out == nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid operation description response from preflight."}
	}
	return out, nil
}

// Estimate delegates POST /v1/estimate to Python preflight.estimate().
func (e *PythonPreflightEvaluator) Estimate(ctx context.Context, req EstimateRequest) (map[string]any, error) {
	params := req.Params
	if params == nil {
		params = map[string]any{}
	}
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:            "estimate",
		Op:                req.Op,
		Params:            params,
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
	return out, nil
}

// PrepareSubmission delegates job_paths.prepare_submission() to Python without acquiring owner.guard.
func (e *PythonPreflightEvaluator) PrepareSubmission(ctx context.Context, req PrepareRequest) (*PreparedSubmission, error) {
	params := req.Params
	if params == nil {
		params = map[string]any{}
	}
	raw, err := e.invoke(ctx, preflightBridgeRequest{
		Action:           "prepare",
		Op:               req.Op,
		Params:           params,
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
		Action:  "list_lookups",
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
		Action:  "run_lookup",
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

func (e *PythonPreflightEvaluator) invoke(ctx context.Context, req preflightBridgeRequest) (json.RawMessage, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if req.Context.Allowed != nil {
		if err := ValidateAllowedRoots(req.Context.Allowed); err != nil {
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
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	executable := e.Executable
	args := e.Args
	if executable == "" {
		executable = "python3"
		args = []string{"-c", pythonPreflightBridgeScript}
	} else if len(args) == 0 {
		args = []string{"-c", pythonPreflightBridgeScript}
	}

	resolved, err := runner.PlatformCommand(executable, args)
	if err != nil {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "preflight_unavailable",
			Message: "Python preflight runtime is unavailable.",
		}
	}

	payload, err := json.Marshal(req)
	if err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not encode preflight request."}
	}
	payload = append(payload, '\n')

	cmd := exec.Command(resolved.Executable, resolved.Args...)
	if e.Cwd != "" {
		cmd.Dir = e.Cwd
	}
	cmd.Env = scrubBridgeEnv(e.Env)
	runner.ConfigureProcessGroup(cmd, false)

	cmd.Stdin = bytes.NewReader(payload)
	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not create preflight stdout pipe."}
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not create preflight stderr pipe."}
	}

	if err := cmd.Start(); err != nil {
		return nil, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "preflight_unavailable",
			Message: fmt.Sprintf("Could not start Python preflight: %v", err),
		}
	}

	// Terminate the child process group cleanly if runCtx expires or is cancelled.
	watchDone := make(chan struct{})
	go func() {
		select {
		case <-runCtx.Done():
			if cmd.Process != nil {
				termCtx, termCancel := context.WithTimeout(context.Background(), 2*time.Second)
				_ = runner.TerminateProcessTree(termCtx, cmd.Process.Pid, 500*time.Millisecond)
				termCancel()
			}
		case <-watchDone:
		}
	}()

	var (
		stdoutBuf []byte
		stderrBuf []byte
		outErr    error
		errCh     = make(chan struct{})
	)
	go func() {
		defer close(errCh)
		stderrBuf, _ = io.ReadAll(io.LimitReader(stderrPipe, maxPreflightStderrBytes))
	}()
	stdoutBuf, outErr = io.ReadAll(io.LimitReader(stdoutPipe, maxPreflightStdoutBytes+1))
	<-errCh
	waitErr := cmd.Wait()
	close(watchDone)

	if runCtx.Err() != nil {
		if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			return nil, &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
		}
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "cancelled", Message: "Operation preflight was cancelled."}
	}
	if outErr != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not read preflight response."}
	}
	if len(stdoutBuf) > maxPreflightStdoutBytes {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Preflight response exceeded size limit."}
	}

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
			Status:     status,
			Code:       code,
			Message:    resp.Error.Message,
			OnlineOnly: resp.Error.OnlineOnly.Clone(),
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
		upper := strings.ToUpper(k)
		if upper == "GFC_API_TOKEN" || upper == "GFC_UPSTREAM_TOKEN" {
			continue
		}
		out = append(out, kv)
	}
	return out
}

// pythonPreflightBridgeScript delegates domain bioinformatics preflight and catalog queries
// directly to the shipped Python wgsextract_cli.server modules via stdin/stdout JSON, without
// instantiating JobManager (so Go's NativeJobManager keeps exclusive ownership of owner.guard).
const pythonPreflightBridgeScript = `import json, sys
from dataclasses import replace
from pathlib import Path

def _respond(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":"), default=str) + "\n")
    sys.stdout.flush()

def _make_guard(ctx):
    from wgsextract_cli.core.folder_scope import is_network_path
    from wgsextract_cli.server.operations import PathGuard, RequestError
    allowed = ctx.get("allowed")
    if allowed is None:
        return None
    for root in allowed:
        text = str(root)
        if "\0" in text or is_network_path(text):
            raise RequestError(400, "usage", "Allowed folders must be local paths, not network or device paths.")
    catalog_root = Path(ctx["catalog_root"]) if ctx.get("catalog_root") else None
    return PathGuard(
        allowed,
        allow_destructive=bool(ctx.get("allow_destructive")),
        allow_reference_removal=bool(ctx.get("allow_reference_removal")),
        catalog_root=catalog_root,
    )

def _check_destructive_independent(params, ctx):
    from wgsextract_cli.server.operations import REFERENCE_REMOVAL, RequestError
    allow_destructive = bool(ctx.get("allow_destructive"))
    allow_ref_removal = bool(ctx.get("allow_reference_removal"))
    if params.deletes_data() and not (
        allow_destructive
        or (allow_ref_removal and params.COMMAND.replace(" ", "/") == REFERENCE_REMOVAL)
    ):
        raise RequestError(
            403,
            "destructive",
            f"{params.COMMAND} would delete data; the server does that only when started with serve --allow-destructive.",
        )
    if (
        params.COMMAND.replace(" ", "/") == REFERENCE_REMOVAL
        and not allow_destructive
        and not getattr(params, "expected", None)
    ):
        raise RequestError(400, "usage", "Confirm the current catalog entry with its removal token.")

def main():
    from wgsextract_cli.api._runtime import use_config
    from wgsextract_cli.core.paths import is_cloud_offline_path
    from wgsextract_cli.server import job_paths, online_only_approval, preflight, queries
    from wgsextract_cli.server.operations import RequestError, find, operations, params_from_json
    from wgsextract_cli.server.queries import QUERIES

    req = json.loads(sys.stdin.read() or "{}")
    action = req.get("action")
    ctx = req.get("context") or {}
    if ctx.get("config_path"):
        use_config(ctx["config_path"])
    allowed = ctx.get("allowed")

    try:
        guard = _make_guard(ctx)
        if action == "list_ops":
            items = []
            for op in operations().values():
                desc = (
                    f"{op.summary} ("
                    + (f"\x60wgsextract {op.command}\x60" if op.params.certification_path() else "server-only operation")
                    + ("; waits for the result)" if op.kind == "query" else "; starts a background job, follow it with job_status)")
                    + " "
                    + op.certification.describe()
                )
                items.append({
                    "op": op.name,
                    "tool_name": op.tool_name,
                    "command": op.command,
                    "kind": op.kind,
                    "summary": op.summary,
                    "description": desc,
                    "certification": op.certification.level.value,
                    "destructive": bool(op.may_delete),
                    "deletes": bool(op.deletes),
                    "input_schema": op.schema(read_only=False),
                    "read_only_schema": op.schema(read_only=True),
                })
            _respond({"ok": True, "data": items})
            return

        if action == "describe_op":
            op = find(str(req.get("op") or ""))
            _respond({"ok": True, "data": op.describe_http(bool(ctx.get("allow_destructive")))})
            return

        if action == "estimate":
            class _EstimateAdapter:
                def __init__(self):
                    self.working_copy_overrides = ctx.get("working_copy_overrides") or {}
                def prepare_submission(self, op, raw, g, *, rerun=False, allow_online_only=False):
                    return job_paths.prepare_submission(
                        op, raw, g,
                        allowed=allowed,
                        network=ctx.get("network"),
                        allow_large_download=bool(ctx.get("allow_large_download")),
                        rerun=rerun,
                        default_outdir=ctx.get("default_outdir"),
                        allow_online_only=allow_online_only,
                    )
            est_guard = guard if guard is not None else _make_guard({"allowed": []})
            payload = {"op": req.get("op"), "params": req.get("params") or {}}
            result = preflight.estimate(
                payload,
                est_guard,
                _EstimateAdapter(),
                rerun=bool(req.get("rerun")),
                check_dependencies=bool(req.get("check_dependencies")),
                caller_checks=bool(req.get("caller_checks")),
            )
            _respond({"ok": True, "data": result})
            return

        if action == "prepare":
            op = find(str(req.get("op") or ""))
            raw_params = req.get("params")
            if raw_params is None:
                raw_params = {}
            if req.get("read_only"):
                typed = params_from_json(op, raw_params, read_only=True)
                typed = replace(typed, **op.read_only_values())
                raw_params = op.request_values(typed)
            original = params_from_json(op, raw_params)
            if guard is None:
                _check_destructive_independent(original, ctx)
            sub = job_paths.prepare_submission(
                op,
                raw_params,
                guard,
                allowed=allowed,
                network=ctx.get("network"),
                allow_large_download=bool(ctx.get("allow_large_download")),
                rerun=bool(req.get("rerun")),
                default_outdir=ctx.get("default_outdir"),
                allow_online_only=bool(req.get("allow_online_only")),
            )
            if guard is None:
                _check_destructive_independent(sub.params, ctx)
            write_folders = sorted(job_paths.write_folders(op, sub.values, ctx.get("default_outdir")))
            out = {
                "op": op.name,
                "kind": op.kind,
                "params": sub.values,
                "outdir": sub.outdir,
                "write_folders": write_folders,
                "diagnostic": sub.diagnostic,
                "online_only_files": [p.name for p in sub.online_only],
                "online_only_keys": [online_only_approval.approval_path_key(p) for p in sub.online_only],
                "unconfirmed_references": online_only_approval.reference_names(sub.unconfirmed_references),
                "unconfirmed_reference_keys": [online_only_approval.approval_path_key(p) for p in sub.unconfirmed_references],
                "unconfirmed_annotations": [p.name for p in sub.unconfirmed_annotations],
                "online_only_digest": sub.online_only_digest or "",
                "deletes": bool(original.deletes_data() or sub.params.deletes_data()),
            }
            _respond({"ok": True, "data": out})
            return

        if action == "list_lookups":
            items = [
                {
                    "name": q.name,
                    "route": q.route,
                    "summary": q.summary,
                    "input_schema": q.schema,
                }
                for q in QUERIES.values()
            ]
            _respond({"ok": True, "data": items})
            return

        if action == "run_lookup":
            from wgsextract_cli.core.dataless_io import without_dataless_materialization
            name = str(req.get("name") or "")
            if name not in QUERIES:
                raise RequestError(404, "unknown_op", f"Unknown lookup {name!r}.")
            lookup_guard = guard if guard is not None else _make_guard({"allowed": []})
            q = QUERIES[name]
            args = req.get("args") or {}
            parsed = q.inputs.parse(args)
            target = queries._path(lookup_guard, parsed)
            if name == "report_section":
                target = queries._report_file(lookup_guard, target)
            if is_cloud_offline_path(target):
                raise online_only_approval.OnlineOnlyRefused([target], changed=False)
            with without_dataless_materialization():
                data = q.run(lookup_guard, args)
            _respond({"ok": True, "data": data})
            return

        raise RequestError(400, "usage", f"Unknown preflight action {action!r}.")
    except RequestError as err:
        err_obj = {"status": err.status, "code": err.code, "message": str(err)}
        if isinstance(err, online_only_approval.OnlineOnlyRefused):
            err_obj["online_only"] = {
                "files": err.files,
                "references": err.references,
                "digest": err.digest,
            }
        _respond({"ok": False, "error": err_obj})
    except Exception as exc:
        _respond({"ok": False, "error": {"status": 500, "code": "internal", "message": f"Preflight failed: {exc}"}})

if __name__ == "__main__":
    main()
`
