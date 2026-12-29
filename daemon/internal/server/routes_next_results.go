package server

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

const (
	wgseFP1BlockBytes = 1 << 20 // 1 MiB block size for wgse-fp1 sampling
)

var (
	maxRelatednessTableBytes = policy.Default().Limits.Queries.MaxRelatednessTableBytes
	nextLogPreviewQuery      = fmt.Sprintf(
		"tail=%d&max_bytes=%d",
		policy.Default().Limits.Jobs.LogPreviewTailLines,
		policy.Default().Limits.Jobs.LogPreviewMaxBytes,
	)
)

var (
	nextJobActionRe  = regexp.MustCompile(`^/api/next/jobs/([A-Za-z0-9-]+)(?:/(events|log|coverage|report|variants))?$`)
	nextJobResultRe  = regexp.MustCompile(`^/api/next/jobs/([A-Za-z0-9-]+)/(outputs|provenance|source|current|relatedness|segments)(?:/([A-Za-z0-9_-]{43})/(reveal|reuse))?$`)
	nextJobRerunRe   = regexp.MustCompile(`^/api/next/jobs/([A-Za-z0-9-]+)/rerun$`)
	nextJobAltOutRe  = regexp.MustCompile(`^/api/next/jobs/([A-Za-z0-9-]+)/alternate-output$`)
	nextFullLogRe    = regexp.MustCompile(`^/next-job-log/([A-Za-z0-9-]+)/([A-Za-z0-9_-]{43})$`)
	v1JobArtifactRe  = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/(variants|report)$`)
	wgseFP1Re        = regexp.MustCompile(`^wgse-fp1:[a-f0-9]{64}$`)
	tsvExtRe         = regexp.MustCompile(`(?i)\.tsv$`)
	jsonExtRe        = regexp.MustCompile(`(?i)\.json$`)
	variantDBFileRe  = regexp.MustCompile(`_variants\.sqlite$`)
	variantTabFileRe = regexp.MustCompile(`_variants\.(?:tsv|parquet)$`)
	reportJSONFileRe = regexp.MustCompile(`_personal_report\.json$`)

	allowedVariantQueryParams = map[string]struct{}{
		"gene":           {},
		"rsid":           {},
		"region":         {},
		"clinvar":        {},
		"min_confidence": {},
		"cursor":         {},
	}
	allowedReportQueryParams = map[string]struct{}{
		"section": {},
	}
)

type jobFileArtifact struct {
	Retained *bool    `json:"retained,omitempty"`
	Samples  []string `json:"samples,omitempty"`
}

type jobFileMetrics struct {
	Format string `json:"format,omitempty"`
	Locus  string `json:"locus,omitempty"`
}

type jobFileRecord struct {
	Path          string           `json:"path"`
	CanonicalPath *string          `json:"canonical_path,omitempty"`
	Fingerprint   string           `json:"fingerprint,omitempty"`
	Index         string           `json:"index,omitempty"`
	Artifact      *jobFileArtifact `json:"artifact,omitempty"`
	Exists        *bool            `json:"exists,omitempty"`
	SizeBytes     *int64           `json:"size_bytes,omitempty"`
	Mtime         *string          `json:"mtime,omitempty"`
	Role          string           `json:"role,omitempty"`
	Kind          string           `json:"kind,omitempty"`
	Label         string           `json:"label,omitempty"`
	Metrics       *jobFileMetrics  `json:"metrics,omitempty"`
}

type jobResultSnapshot struct {
	Inputs     []jobFileRecord `json:"inputs,omitempty"`
	Outputs    []jobFileRecord `json:"outputs,omitempty"`
	Manifest   string          `json:"manifest,omitempty"`
	Metrics    map[string]any  `json:"metrics,omitempty"`
	Details    map[string]any  `json:"details,omitempty"`
	Provenance any             `json:"provenance,omitempty"`
}

type jobSnapshot struct {
	ID         string             `json:"id"`
	Op         string             `json:"op"`
	Status     string             `json:"status"`
	Started    string             `json:"started"`
	StartedNs  int64              `json:"-"`
	Finished   string             `json:"finished"`
	FinishedNs int64              `json:"-"`
	Params     map[string]any     `json:"params,omitempty"`
	Result     *jobResultSnapshot `json:"result,omitempty"`

	ConfigFingerprint         string `json:"-"`
	ConfigMetadataFingerprint string `json:"-"`
	ConfigAllLocal            bool   `json:"-"`
}

type checkedFileResult struct {
	state      string // "available", "denied", "changed", "missing", "not_saved"
	resolved   string
	identity   FileIdentity
	onlineOnly bool
}

func isNextJobRoute(pathname string) bool {
	return pathname == "/api/next/jobs" ||
		strings.HasPrefix(pathname, "/api/next/jobs/") ||
		nextFullLogRe.MatchString(pathname)
}

func (s *Server) receiptFor(jobID string, output jobFileRecord, kind string) string {
	if kind == "" {
		kind = "output"
	}
	var canonical any
	if output.CanonicalPath != nil {
		canonical = *output.CanonicalPath
	}
	var exists any
	if output.Exists != nil {
		exists = *output.Exists
	}
	var mtime any
	if output.Mtime != nil {
		mtime = *output.Mtime
	}
	var sizeBytes any
	if output.SizeBytes != nil {
		sizeBytes = *output.SizeBytes
	}
	encoded, _ := json.Marshal([]any{kind, jobID, output.Path, canonical, exists, mtime, sizeBytes})
	mac := hmac.New(sha256.New, []byte(s.cfg.APIToken))
	mac.Write(encoded)
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func (s *Server) logTicket(jobID, scope string) string {
	mac := hmac.New(sha256.New, []byte(s.cfg.APIToken))
	mac.Write([]byte("next-job-log:" + jobID + ":" + scope))
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func (s *Server) logTicketScope(ws workspaceSnapshot) string {
	if ws.upstreamToken != "" {
		return ws.upstreamToken
	}
	if ws.nativeJobs != nil {
		return fmt.Sprintf("native:%d", ws.generation)
	}
	return ""
}

func checkJobFileRecord(output jobFileRecord, roots []string, requireIdentity bool) checkedFileResult {
	return checkJobFileRecordWithExact(output, roots, nil, requireIdentity)
}

func checkJobFileRecordWithExact(output jobFileRecord, roots []string, exactAllowed map[string]struct{}, requireIdentity bool) checkedFileResult {
	file := output.Path
	expected := file
	if output.CanonicalPath != nil && *output.CanonicalPath != "" {
		expected = *output.CanonicalPath
	}
	if !isLocalAbsolutePath(file) || !isLocalAbsolutePath(expected) {
		return checkedFileResult{state: "denied"}
	}
	cleanedFile := filepath.Clean(file)
	cleanedExpected := filepath.Clean(expected)

	if len(roots) == 0 {
		return checkedFileResult{state: "denied"}
	}
	inRoot := false
	for _, root := range roots {
		if pathInsideRoot(root, cleanedExpected) {
			inRoot = true
			break
		}
	}
	exactMatched := false
	if !inRoot && len(exactAllowed) > 0 {
		noDotDot := func(raw string) bool {
			for _, seg := range strings.FieldsFunc(raw, func(r rune) bool { return r == '/' || r == '\\' }) {
				if seg == ".." {
					return false
				}
			}
			return true
		}
		if noDotDot(file) && noDotDot(expected) {
			_, expOK := exactAllowed[library.PathKey(cleanedExpected)]
			_, fileOK := exactAllowed[library.PathKey(cleanedFile)]
			if expOK && fileOK {
				inRoot = true
				exactMatched = true
			}
		}
	}
	if !inRoot {
		return checkedFileResult{state: "denied"}
	}
	if (output.Exists != nil && !*output.Exists) || (output.Artifact != nil && output.Artifact.Retained != nil && !*output.Artifact.Retained) {
		return checkedFileResult{state: "not_saved"}
	}

	var (
		recordedNs  int64
		hasRecorded bool
	)
	if output.Mtime != nil {
		recordedNs, hasRecorded = recordedTimeNs(*output.Mtime)
	}
	hasSize := output.SizeBytes != nil
	if requireIdentity && (output.Exists == nil || !*output.Exists || !hasSize || !hasRecorded) {
		return checkedFileResult{state: "denied"}
	}

	// If the receipt recorded a symlink alias pointing to canonical_path, verify the alias
	// still resolves to the exact canonical_path before inspecting canonical_path with O_NOFOLLOW.
	if !sameCanonicalPath(cleanedFile, cleanedExpected) {
		var (
			aliasTarget string
			aliasErr    error
		)
		scopeErr := dataless.WithoutRecall(func() error {
			aliasTarget, aliasErr = filepath.EvalSymlinks(cleanedFile)
			return nil
		})
		if scopeErr != nil {
			return checkedFileResult{state: "denied"}
		}
		if aliasErr != nil {
			if errors.Is(aliasErr, os.ErrNotExist) {
				return checkedFileResult{state: "missing"}
			}
			return checkedFileResult{state: "denied"}
		}
		if !sameCanonicalPath(aliasTarget, cleanedExpected) {
			return checkedFileResult{state: "denied"}
		}
	}

	// Confined metadata-only inspection with O_NOFOLLOW/OBJ_DONT_REPARSE across EVERY component
	// of both the allowed root and the relative path:
	//   - refuses replaced root symlinks (P0)
	//   - never opens file data / never recalls online-only cloud files (P1)
	//   - never blocks on POSIX FIFOs (P1)
	statRoots := roots
	if exactMatched {
		statRoots = []string{filepath.Dir(cleanedExpected)}
	}
	id, resolved, onlineOnly, err := statConfinedRegularFile(cleanedExpected, statRoots, nil)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return checkedFileResult{state: "missing"}
		}
		return checkedFileResult{state: "denied"}
	}

	// Never re-resolve expected with EvalSymlinks: both expected and resolved are canonical.
	if !sameCanonicalPath(cleanedExpected, resolved) {
		return checkedFileResult{state: "denied"}
	}

	if (hasSize && *output.SizeBytes != id.Size) || !matchesRecordedMtime(id.MtimeNs, recordedNs, hasRecorded) {
		return checkedFileResult{state: "changed"}
	}
	return checkedFileResult{
		state:      "available",
		resolved:   resolved,
		identity:   id,
		onlineOnly: onlineOnly,
	}
}

func (s *Server) handleNextJobs(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	pathname := r.URL.Path
	method := r.Method
	directDesktop := auth.IsLocalDesktopRequest(r, info.listenPort)
	local := directDesktop && info.desktopAuthenticated

	// Full-log download link: opened via ordinary browser navigation (<a href="/next-job-log/...">)
	// without X-GFC-Token. Require direct desktop loopback + valid job/upstream-bound HMAC ticket.
	if fullLogMatch := nextFullLogRe.FindStringSubmatch(pathname); fullLogMatch != nil {
		if method != http.MethodGet || !isRawPathClean(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		if !directDesktop {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job logs are only available on this computer.", Code: "desktop_only"}, false)
			return
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Log downloads do not accept query parameters.", Code: "usage"}, false)
			return
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job requests do not accept a body.", Code: "bad_length"}, false)
			return
		}
		owner := s.acquireRequestWorkspace(w, false)
		if owner == nil {
			return
		}
		defer owner.Release()
		ws := owner.mustSnapshot()
		jobID, providedTicket := fullLogMatch[1], fullLogMatch[2]
		if ws.nativeJobs != nil {
			expectedTicket := s.logTicket(jobID, s.logTicketScope(ws))
			if !auth.ValidAPIToken(providedTicket, expectedTicket) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
				return
			}
			s.streamNativeFullLogDownload(w, ws.nativeJobs, jobID)
			return
		}
		if ws.upstream == nil || ws.upstreamToken == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job server unavailable.", Code: "upstream_unavailable"}, false)
			return
		}
		expectedTicket := s.logTicket(jobID, ws.upstreamToken)
		if !auth.ValidAPIToken(providedTicket, expectedTicket) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodGet,
			upstreamPath:        "/v1/jobs/" + jobID + "/log",
			upstreamQuery:       "tail=0",
			headers:             make(http.Header),
			jobServerErrorShape: false,
			allowLogTruncated:   true,
			attachmentFilename:  jobID + ".log",
			workspace:           owner, // pin to the exact snapshot whose upstreamToken authenticated the ticket
		})
		return
	}

	if !isRawPathClean(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	// Body-bearing desktop-only job submission routes under /api/next/jobs/*:
	if pathname == "/api/next/jobs/analysis-batch" {
		if method != http.MethodPost {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
		s.handleAnalysisBatchRoute(w, r, info, false)
		return
	}
	if rm := nextJobRerunRe.FindStringSubmatch(pathname); rm != nil {
		if method != http.MethodPost {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
		s.handleJobRerun(w, r, info, rm[1], false)
		return
	}
	if am := nextJobAltOutRe.FindStringSubmatch(pathname); am != nil {
		if method != http.MethodPost {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
			return
		}
		s.handleAlternateOutputRoute(w, r, info, am[1], false)
		return
	}

	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job requests do not accept a body.", Code: "bad_length"}, false)
		return
	}

	// 1. Job result adapters: outputs, provenance, current, relatedness, segments, outputs/{receipt}/reveal, source/{receipt}/reuse
	if rm := nextJobResultRe.FindStringSubmatch(pathname); rm != nil {
		jobID, action, receipt, mutation := rm[1], rm[2], rm[3], rm[4]
		validGet := method == http.MethodGet && receipt == "" && (action == "outputs" || action == "provenance" || action == "current" || action == "relatedness" || action == "segments")
		validPost := method == http.MethodPost && receipt != "" && ((action == "outputs" && mutation == "reveal") || (action == "source" && mutation == "reuse"))
		if !validGet && !validPost {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		if receipt != "" || (action != "outputs" && action != "relatedness") {
			if !local {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job output actions are only available on this computer.", Code: "desktop_only"}, false)
				return
			}
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job result routes do not accept query parameters.", Code: "usage"}, false)
			return
		}
		s.handleNextJobResult(w, r, jobID, action, receipt, local)
		return
	}

	// 2. Native Go job manager & SSE hub routes (when configured).
	if s.handleNativeNextJobs(w, r, info) {
		return
	}

	// 3. Job list, single job, DELETE job, events, log, coverage, report, variants
	if pathname == "/api/next/jobs" {
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return
		}
		headers := make(http.Header)
		if local {
			headers.Set("X-WGSE-Job-Inputs", "1")
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodGet,
			upstreamPath:        "/v1/jobs",
			upstreamQuery:       "detail=1",
			headers:             headers,
			jobServerErrorShape: false,
			rememberResultPaths: local,
		})
		return
	}

	am := nextJobActionRe.FindStringSubmatch(pathname)
	if am == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}
	jobID, action := am[1], am[2]

	if method == http.MethodDelete && action == "" {
		if !local {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
			return
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodDelete,
			upstreamPath:        "/v1/jobs/" + jobID,
			headers:             make(http.Header),
			jobServerErrorShape: false,
		})
		return
	}
	if method != http.MethodGet {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	switch action {
	case "":
		headers := make(http.Header)
		if local {
			headers.Set("X-WGSE-Job-Inputs", "1")
			headers.Set("X-WGSE-Job-Invocation", "1")
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodGet,
			upstreamPath:        "/v1/jobs/" + jobID,
			headers:             headers,
			jobServerErrorShape: false,
			rememberResultPaths: local,
		})
	case "events":
		headers := make(http.Header)
		if lastID := r.Header.Get("Last-Event-ID"); lastEventIDRe.MatchString(lastID) {
			headers.Set("Last-Event-ID", lastID)
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodGet,
			upstreamPath:        "/v1/jobs/" + jobID + "/events",
			headers:             headers,
			jobServerErrorShape: false,
		})
	case "log":
		if !local {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job logs are only available on this computer.", Code: "desktop_only"}, false)
			return
		}
		owner := s.acquireRequestWorkspace(w, false)
		if owner == nil {
			return
		}
		defer owner.Release()
		ws := owner.mustSnapshot()
		if ws.upstream == nil || ws.upstreamToken == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job server unavailable.", Code: "upstream_unavailable"}, false)
			return
		}
		ticket := s.logTicket(jobID, ws.upstreamToken)
		w.Header().Set("X-WGSE-Full-Log", "/next-job-log/"+jobID+"/"+ticket)
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodGet,
			upstreamPath:        "/v1/jobs/" + jobID + "/log",
			upstreamQuery:       nextLogPreviewQuery,
			headers:             make(http.Header),
			jobServerErrorShape: false,
			allowLogTruncated:   true,
			workspace:           owner,
		})
	case "coverage":
		if !local {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job output actions are only available on this computer.", Code: "desktop_only"}, false)
			return
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job result routes do not accept query parameters.", Code: "usage"}, false)
			return
		}
		s.handleJobCoverage(w, r, jobID, local, false)
	case "report", "variants":
		s.handleSavedArtifactRoute(w, r, jobID, action, local, false)
	}
}

func (s *Server) handleJobCoverage(w http.ResponseWriter, r *http.Request, jobID string, local, jobServerErrorShape bool) {
	if !local {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job output actions are only available on this computer.", Code: "desktop_only"}, jobServerErrorShape)
		return
	}
	if r.URL.RawQuery != "" {
		msg := "Job result routes do not accept query parameters."
		if jobServerErrorShape {
			msg = "Coverage results do not accept parameters."
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: msg, Code: "usage"}, jobServerErrorShape)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job requests do not accept a body.", Code: "bad_length"}, jobServerErrorShape)
		return
	}

	owner := s.acquireRequestWorkspace(w, jobServerErrorShape)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	// Preserve hybrid-mode upstream proxy fallback whenever an upstream server is attached.
	if ws.upstream != nil && ws.upstreamToken != "" {
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodGet,
			upstreamPath:        "/v1/jobs/" + jobID + "/coverage",
			headers:             make(http.Header),
			jobServerErrorShape: jobServerErrorShape,
			workspace:           owner,
		})
		return
	}
	if ws.nativeJobs == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job server unavailable.", Code: "upstream_unavailable"}, jobServerErrorShape)
		return
	}

	snap, err := ws.nativeJobs.Get(jobID)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}
	op := snap.Op()
	if op != "qc/coverage" {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusNotFound,
			Code:    "no_coverage_result",
			Message: "This job did not calculate coverage.",
		}, jobServerErrorShape)
		return
	}

	fullView := snap.View(jobs.ViewOptions{
		Full:          true,
		IncludeInputs: true,
	})
	rawView, merr := json.Marshal(fullView)
	if merr != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not encode job snapshot."}, jobServerErrorShape)
		return
	}
	var (
		jobMap  map[string]any
		jobSnap jobSnapshot
	)
	if uerr := json.Unmarshal(rawView, &jobMap); uerr != nil || jobMap == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not decode job snapshot."}, jobServerErrorShape)
		return
	}
	if uerr := json.Unmarshal(rawView, &jobSnap); uerr != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not decode job snapshot."}, jobServerErrorShape)
		return
	}
	if jobSnap.Status != "succeeded" || jobSnap.Result == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "coverage_source_unverified",
			Message: "The alignment for this result could not be verified.",
		}, jobServerErrorShape)
		return
	}

	roots, herr := s.allowedPathsWithSnapshot(r.Context(), ws)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}

	// Verify the single alignment input receipt before delegating fingerprint verification to Python.
	var inputRec *jobFileRecord
	inputCount := 0
	for i := range jobSnap.Result.Inputs {
		if jobSnap.Result.Inputs[i].Role == "input" {
			inputCount++
			inputRec = &jobSnap.Result.Inputs[i]
		}
	}
	if inputCount != 1 || inputRec == nil || (inputRec.Kind != "bam" && inputRec.Kind != "cram") {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "coverage_source_unverified",
			Message: "The alignment for this result could not be verified.",
		}, jobServerErrorShape)
		return
	}

	checked := checkJobFileRecord(*inputRec, roots, true)
	if checked.state != "available" {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "coverage_source_unverified",
			Message: "The alignment for this result could not be verified.",
		}, jobServerErrorShape)
		return
	}
	if checked.onlineOnly || s.isOnlineOnlyArtifact(r.Context(), ws, checked.resolved, true) {
		msg := fmt.Sprintf("Make %s available on this device first.", baseFileName(checked.resolved))
		if !local {
			msg = "Make this file available on the host device first."
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
			Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
			Message: msg,
		}, jobServerErrorShape)
		return
	}

	// Optionally pin the coverage_bins TSV output when requested & retained & local.
	var binsIdentity *jobs.ArtifactIdentity
	if op == "qc/coverage" && !isTruthyParam(jobSnap.Params["quick"]) && !isTruthyParam(jobSnap.Params["by"]) &&
		(jobSnap.Params["bins"] == true || jobSnap.Params["with_bins"] == true) {
		var binsRec *jobFileRecord
		binsCount := 0
		for i := range jobSnap.Result.Outputs {
			if jobSnap.Result.Outputs[i].Role == "coverage_bins" {
				binsCount++
				binsRec = &jobSnap.Result.Outputs[i]
			}
		}
		if binsCount == 1 && binsRec != nil && binsRec.Kind == "tsv" &&
			(binsRec.Artifact == nil || binsRec.Artifact.Retained == nil || *binsRec.Artifact.Retained) {
			binsChecked := checkJobFileRecord(*binsRec, roots, true)
			if binsChecked.state == "available" && !binsChecked.onlineOnly &&
				!s.isOnlineOnlyArtifact(r.Context(), ws, binsChecked.resolved, true) {
				binsIdentity = binsChecked.identity.pythonArtifactIdentity()
			}
		}
	}

	wf, ok := s.preflight.(jobs.JobWorkflowEvaluator)
	if !ok || wf == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Code:    "upstream_unavailable",
			Message: "Coverage lookup is unavailable.",
		}, jobServerErrorShape)
		return
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
		return
	}

	pctx := s.buildPreflightContextForWorkspace(ws, local)
	pctx.Allowed = roots
	pctx.ExpectedIdentity = checked.identity.pythonArtifactIdentity()
	if pctx.ExpectedIdentity == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "coverage_source_unverified",
			Message: "The alignment for this result could not be verified.",
		}, jobServerErrorShape)
		return
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	outcome, err := wf.JobCoverage(callCtx, jobs.JobCoverageRequest{
		Job:          jobMap,
		BinsIdentity: binsIdentity,
		Context:      pctx,
	})
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
		return
	}
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		if ws.ctx.Err() != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
			return
		}
		if !local {
			writeRemoteSavedArtifactError(w, err, jobServerErrorShape)
			return
		}
		writeJobsError(w, err, jobServerErrorShape)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, outcome)
}

func (s *Server) handleSavedArtifactRoute(w http.ResponseWriter, r *http.Request, jobID, kind string, local, jobServerErrorShape bool) {
	isVariants := kind == "variants"
	allowedParams := allowedReportQueryParams
	expectedOp := "report/make"
	if isVariants {
		allowedParams = allowedVariantQueryParams
		expectedOp = "vcf/export"
	}
	parsedQ, herr := validateAllowedQueryParams(r.URL.RawQuery, allowedParams)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}

	owner := s.acquireRequestWorkspace(w, jobServerErrorShape)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.nativeJobs == nil && (ws.upstream == nil || ws.upstreamToken == "") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Upstream job server unavailable.", Code: "upstream_unavailable"}, jobServerErrorShape)
		return
	}
	releaseReader := s.acquireResultReader(ws.generation)
	defer releaseReader()

	jobPtr, herr := s.readJobSnapshotWithSnapshot(r.Context(), ws, jobID, false)
	if herr != nil {
		if herr.Status == http.StatusNotFound {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job has no saved result of that type.", Code: "not_found"}, jobServerErrorShape)
			return
		}
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	job := *jobPtr
	if job.ID != jobID || job.Op != expectedOp || job.Status != "succeeded" || job.Result == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job has no saved result of that type.", Code: "not_found"}, jobServerErrorShape)
		return
	}

	var artifact *jobFileRecord
	if isVariants {
		for i := range job.Result.Outputs {
			f := &job.Result.Outputs[i]
			if f.Exists != nil && *f.Exists && isLocalAbsolutePath(f.Path) && f.Role == "variant_database" && variantDBFileRe.MatchString(f.Path) {
				artifact = f
				break
			}
		}
		if artifact == nil {
			for i := range job.Result.Outputs {
				f := &job.Result.Outputs[i]
				if f.Exists != nil && *f.Exists && isLocalAbsolutePath(f.Path) && f.Role == "variant_table" && variantTabFileRe.MatchString(f.Path) {
					artifact = f
					break
				}
			}
		}
	} else {
		for i := range job.Result.Outputs {
			f := &job.Result.Outputs[i]
			if f.Exists != nil && *f.Exists && isLocalAbsolutePath(f.Path) && f.Role == "report_json" && reportJSONFileRe.MatchString(f.Path) {
				artifact = f
				break
			}
		}
	}
	if artifact == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job did not save a readable artifact.", Code: "not_found"}, jobServerErrorShape)
		return
	}

	roots, herr := s.allowedPathsWithSnapshot(r.Context(), ws)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	checked := checkJobFileRecord(*artifact, roots, false)
	switch checked.state {
	case "missing":
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "The saved file was moved or deleted.", Code: "not_found"}, jobServerErrorShape)
		return
	case "changed":
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The saved file changed after this job finished.", Code: "file_changed"}, jobServerErrorShape)
		return
	case "available":
		// ok
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "The saved file is no longer accessible.", Code: "path_not_allowed"}, jobServerErrorShape)
		return
	}

	if checked.onlineOnly || s.isOnlineOnlyArtifact(r.Context(), ws, checked.resolved, true) {
		msg := fmt.Sprintf("Make %s available on this device first.", baseFileName(checked.resolved))
		if !local {
			msg = "Make this file available on the host device first."
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
			Message: msg,
			Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
		}, jobServerErrorShape)
		return
	}

	if !local && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), jobServerErrorShape)
		return
	}

	fileChanged := &auth.HTTPError{Status: http.StatusConflict, Message: "The saved file changed after this job finished.", Code: "file_changed"}
	if !savedFileMatchesReceipt(r.Context(), *artifact, checked, roots) {
		writeHTTPError(w, fileChanged, jobServerErrorShape)
		return
	}

	if ws.nativeJobs != nil {
		lookupEval, ok := s.preflight.(jobs.LookupEvaluator)
		if !ok || lookupEval == nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Artifact lookup is unavailable.", Code: "upstream_unavailable"}, jobServerErrorShape)
			return
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
			return
		}
		lookupName := "report_section"
		args := map[string]any{"path": checked.resolved}
		if isVariants {
			lookupName = "query_variants"
			args["limit"] = 25
		}
		for k, vals := range parsedQ {
			if len(vals) > 0 && vals[0] != "" {
				args[k] = vals[0]
			}
		}
		pctx := s.buildPreflightContextForWorkspace(ws, local)
		pctx.Allowed = roots
		pctx.ExpectedIdentity = checked.identity.pythonArtifactIdentity()
		if pctx.ExpectedIdentity == nil {
			writeHTTPError(w, fileChanged, jobServerErrorShape)
			return
		}

		lookupCtx, cancel := context.WithCancel(r.Context())
		defer cancel()
		stopWatch := context.AfterFunc(ws.ctx, cancel)
		defer stopWatch()

		res, err := lookupEval.RunLookup(lookupCtx, lookupName, args, pctx)
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
			return
		}
		if err != nil {
			if r.Context().Err() != nil {
				return
			}
			if ws.ctx.Err() != nil {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
				return
			}
			if !local {
				writeRemoteSavedArtifactError(w, err, jobServerErrorShape)
				return
			}
			writeJobsError(w, err, jobServerErrorShape)
			return
		}
		// Python's pin has no change time, so catch an edit between the two reads here.
		if artifact.Fingerprint != "" {
			after, _, _, aerr := statConfinedRegularFile(checked.resolved, roots, nil)
			if aerr != nil || !fileIdentityEqual(after, checked.identity) {
				writeHTTPError(w, fileChanged, jobServerErrorShape)
				return
			}
		}
		var payload any = res
		if !local {
			payload = projectSavedArtifactForRemote(res)
		}
		w.Header().Set("Cache-Control", "no-store")
		writeJSON(w, http.StatusOK, payload)
		return
	}

	upstreamQ := url.Values{}
	for k, vals := range parsedQ {
		if len(vals) > 0 {
			upstreamQ.Set(k, vals[0])
		}
	}
	upstreamQ.Set("path", checked.resolved)
	if isVariants {
		upstreamQ.Set("limit", "25")
	}

	s.forwardToUpstream(w, r, upstreamForwardSpec{
		method:              http.MethodGet,
		upstreamPath:        "/v1/" + kind,
		upstreamQuery:       upstreamQ.Encode(),
		headers:             make(http.Header),
		jobServerErrorShape: jobServerErrorShape,
		workspace:           owner,
	})
}

func (s *Server) handleNextJobResult(w http.ResponseWriter, r *http.Request, jobID, action, receipt string, local bool) {
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.nativeJobs == nil && (ws.upstream == nil || ws.upstreamToken == "") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job server unavailable.", Code: "upstream_unavailable"}, false)
		return
	}
	releaseReader := s.acquireResultReader(ws.generation)
	defer releaseReader()

	full := action == "provenance" || action == "current"
	jobPtr, herr := s.readJobSnapshotWithSnapshot(r.Context(), ws, jobID, full)
	if herr != nil {
		if herr.Status == http.StatusNotFound {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job receipt is no longer available.", Code: "not_found"}, false)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the saved job receipt.", Code: "upstream_proxy_error"}, false)
		return
	}
	job := *jobPtr
	if job.ID != jobID || job.Result == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No result was saved for this job.", Code: "not_found"}, false)
		return
	}
	if local {
		s.rememberJobSnapshotPaths(&job)
	}
	if action == "provenance" {
		writeJSON(w, http.StatusOK, map[string]any{"provenance": job.Result.Provenance})
		return
	}
	if job.Status == "running" || job.Status == "queued" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This job is still running.", Code: "job_running"}, false)
		return
	}
	if action == "relatedness" && (job.Op != "ancestry/relate" || job.Status != "succeeded") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job has no saved relatedness result.", Code: "not_found"}, false)
		return
	}
	if action == "segments" && (job.Op != "qc/segments" || job.Status != "succeeded") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job has no saved shared DNA result.", Code: "not_found"}, false)
		return
	}

	outputs := job.Result.Outputs
	var singleInput *jobFileRecord
	if local && job.Op == "microarray/make" {
		var inputs []jobFileRecord
		for _, inp := range job.Result.Inputs {
			if inp.Role == "input" {
				inputs = append(inputs, inp)
			}
		}
		if len(inputs) == 1 {
			singleInput = &inputs[0]
		}
	}

	var target *jobFileRecord
	if action == "source" {
		target = singleInput
	} else if receipt != "" {
		for i := range outputs {
			if isLocalAbsolutePath(outputs[i].Path) && s.receiptFor(jobID, outputs[i], "output") == receipt {
				target = &outputs[i]
				break
			}
		}
	}
	if receipt != "" && (target == nil || (action == "source" && s.receiptFor(jobID, *target, "source") != receipt)) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This file receipt is stale. Refresh the result.", Code: "stale_receipt"}, false)
		return
	}

	roots, herr := s.allowedPathsWithSnapshot(r.Context(), ws)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	if action == "relatedness" {
		pairs := readSavedResultText(r.Context(), outputs, "relate_pairs", tsvExtRe, roots)
		samples := readSavedResultText(r.Context(), outputs, "relate_samples", tsvExtRe, roots)
		if !local && s.isRemoteAccessSuppressed() {
			writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
			return
		}
		payload := map[string]any{}
		if pairs != nil {
			payload["pairs"] = *pairs
		}
		if samples != nil {
			payload["samples"] = *samples
		}
		writeJSON(w, http.StatusOK, payload)
		return
	}

	if action == "segments" {
		payload := map[string]any{}
		if table := readSavedResultText(r.Context(), outputs, "segments", tsvExtRe, roots); table != nil {
			payload["segments"] = *table
		}
		if summary := readSavedResultText(r.Context(), outputs, "segments_summary", jsonExtRe, roots); summary != nil && json.Valid([]byte(*summary)) {
			payload["summary"] = json.RawMessage(*summary)
		}
		writeJSON(w, http.StatusOK, payload)
		return
	}

	if action == "current" {
		current := s.isCurrentJobResult(r.Context(), &job, roots)
		params := job.Params
		if params == nil {
			params = map[string]any{}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"op":      job.Op,
			"params":  params,
			"current": current,
		})
		return
	}

	if target != nil {
		checked := checkJobFileRecord(*target, roots, action == "source")
		switch checked.state {
		case "missing":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This file was moved or deleted.", Code: "not_found"}, false)
			return
		case "not_saved":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This job did not save this file.", Code: "not_found"}, false)
			return
		case "changed":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This file changed since the job ran.", Code: "file_changed"}, false)
			return
		case "available":
			// proceed
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This file is not available in the allowed folders.", Code: "path_not_allowed"}, false)
			return
		}
		if action == "source" {
			writeJSON(w, http.StatusOK, map[string]any{"path": checked.resolved})
			return
		}
		if checked.onlineOnly || s.isOnlineOnlyArtifact(r.Context(), ws, checked.resolved, true) {
			writeHTTPError(w, &auth.HTTPError{
				Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
				Message: fmt.Sprintf("Make %s available on this device first.", baseFileName(checked.resolved)),
				Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
			}, false)
			return
		}
		// Reveal in file manager using #2647 detached opener!
		if err := opener.OpenPath(r.Context(), checked.resolved, true, s.openerOptions()); err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: fmt.Sprintf("Could not reveal result file: %v", err)}, false)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}

	// GET /api/next/jobs/{id}/outputs
	files := make([]map[string]any, 0, len(outputs))
	folders := make([]string, 0, len(outputs))
	for outputIndex, output := range outputs {
		if !isLocalAbsolutePath(output.Path) {
			continue
		}
		if r.Context().Err() != nil {
			return
		}
		checked := checkJobFileRecord(output, roots, false)
		if checked.state == "available" {
			folders = append(folders, filepath.Dir(checked.resolved))
		}
		var sizeVal any
		if checked.state == "available" {
			sizeVal = checked.identity.Size
		} else if output.SizeBytes != nil {
			sizeVal = *output.SizeBytes
		}
		entry := map[string]any{
			"receipt":     s.receiptFor(jobID, output, "output"),
			"outputIndex": outputIndex,
			"name":        baseFileName(output.Path),
			"state":       checked.state,
			"viewable":    checked.state == "available" && inlineArtifactType(output.Path, checked.identity.Size) != "",
		}
		if sizeVal != nil {
			entry["size_bytes"] = sizeVal
		}
		if output.Role != "" {
			entry["role"] = output.Role
		}
		if output.Kind != "" {
			entry["kind"] = output.Kind
		}
		if output.Label != "" {
			entry["label"] = output.Label
		}
		if output.Metrics != nil && output.Metrics.Format != "" {
			entry["format"] = output.Metrics.Format
		}
		files = append(files, entry)
	}

	payload := map[string]any{"files": files}
	if local && len(folders) > 0 && len(folders) == len(outputs) {
		firstFolder := folders[0]
		allSame := true
		for _, cand := range folders[1:] {
			if !sameCanonicalPath(firstFolder, cand) {
				allSame = false
				break
			}
		}
		if allSame && len(files) > 0 {
			payload["folderReceipt"] = files[0]["receipt"]
		}
	}
	if singleInput != nil {
		if src := checkJobFileRecord(*singleInput, roots, true); src.state == "available" {
			sum := sha256.Sum256([]byte(src.resolved))
			payload["source"] = map[string]any{
				"id":      hex.EncodeToString(sum[:]),
				"name":    baseFileName(src.resolved),
				"receipt": s.receiptFor(jobID, *singleInput, "source"),
			}
		}
	}
	if !local && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	writeJSON(w, http.StatusOK, payload)
}

func readSavedResultText(ctx context.Context, outputs []jobFileRecord, role string, ext *regexp.Regexp, roots []string) *string {
	var record *jobFileRecord
	for i := range outputs {
		if outputs[i].Role == role && ext.MatchString(outputs[i].Path) {
			record = &outputs[i]
			break
		}
	}
	if record == nil || record.SizeBytes == nil || *record.SizeBytes <= 0 || *record.SizeBytes > maxRelatednessTableBytes {
		return nil
	}
	expectedSize := *record.SizeBytes
	checked := checkJobFileRecord(*record, roots, true)
	if checked.state != "available" || checked.onlineOnly || ctx.Err() != nil ||
		!savedFileMatchesReceipt(ctx, *record, checked, roots) {
		return nil
	}
	f, before, _, err := openConfinedRegularFile(ctx, checked.resolved, roots, false, nil)
	if err != nil {
		return nil
	}
	defer f.Close()

	// checked has the recorded size and time.
	if !fileIdentityEqual(before, checked.identity) {
		return nil
	}

	buf := make([]byte, expectedSize)
	var readErr error
	var after FileIdentity
	var statErr error
	scopeErr := dataless.WithoutRecall(func() error {
		_, readErr = io.ReadFull(f, buf)
		if readErr != nil {
			return nil
		}
		after, statErr = fileHandleIdentity(f)
		return nil
	})
	if scopeErr != nil || readErr != nil || statErr != nil || after.CtimeNs != before.CtimeNs || after.Size != before.Size {
		return nil
	}
	text := string(buf)
	return &text
}

// parsedJobTimestamp records a parsed job timestamp together with whether it
// carries sub-second precision (from internal exact nanoseconds on new job
// records or explicit fractional digits in RFC3339, including ".000000000Z").
type parsedJobTimestamp struct {
	t           time.Time
	hasFraction bool
}

func parseJobTimestamp(raw string, exactNs int64) (parsedJobTimestamp, error) {
	if exactNs > 0 {
		return parsedJobTimestamp{
			t:           time.Unix(0, exactNs).UTC(),
			hasFraction: true,
		}, nil
	}
	trimmed := strings.TrimSpace(raw)
	t, err := time.Parse(time.RFC3339Nano, trimmed)
	if err != nil {
		return parsedJobTimestamp{}, err
	}
	return parsedJobTimestamp{
		t:           t.UTC(),
		hasFraction: strings.Contains(trimmed, "."),
	}, nil
}

// fileTimeAfterReceipt reports whether a filesystem timestamp (nanoseconds
// since Unix epoch) is strictly newer than a job receipt timestamp.
//
// Zero timestamps fail closed (returning true). Timestamps carrying sub-second
// precision use exact nanosecond comparison; legacy whole-second RFC3339
// timestamps compare whole Unix seconds so same-second writes are accepted
// without risking int64 nanosecond overflow near 2262-04-11.
func fileTimeAfterReceipt(fileNs int64, ts parsedJobTimestamp) bool {
	if ts.t.IsZero() {
		return true
	}
	ft := time.Unix(0, fileNs).UTC()
	if ts.hasFraction {
		return ft.After(ts.t)
	}
	return ft.Unix() > ts.t.Unix()
}

func (s *Server) isCurrentJobResult(ctx context.Context, job *jobSnapshot, roots []string) bool {
	if job.Status != "succeeded" || job.Result == nil {
		return false
	}
	startedTS, errS := parseJobTimestamp(job.Started, job.StartedNs)
	finishedTS, errF := parseJobTimestamp(job.Finished, job.FinishedNs)
	if errS != nil || errF != nil {
		return false
	}
	// Legacy records retain the timestamp checks below; they have no layer receipt.
	if job.ConfigFingerprint != "" {
		current := s.configFingerprint()
		if current.Content == "" || current.Metadata == "" {
			return false
		}
		if job.ConfigAllLocal && current.AllLocal {
			if current.Content != job.ConfigFingerprint {
				return false
			}
		} else if current.Metadata != job.ConfigMetadataFingerprint {
			return false
		}
	} else {
		// Check config.toml hasn't changed since the job started.
		cfgPath := s.activeConfigFilePath()
		if cfgPath == "" {
			return false
		}
		var cfgUnchanged bool
		scopeErr := dataless.WithoutRecall(func() error {
			info, err := os.Lstat(cfgPath)
			if err != nil || !info.Mode().IsRegular() {
				return nil
			}
			id := statIdentity(info)
			maxNs := id.MtimeNs
			if id.CtimeNs > maxNs {
				maxNs = id.CtimeNs
			}
			cfgUnchanged = !fileTimeAfterReceipt(maxNs, startedTS)
			return nil
		})
		if scopeErr != nil || !cfgUnchanged {
			return false
		}
	}

	inputPath, _ := job.Params["input"].(string)
	if inputPath == "" {
		return false
	}
	matchedInput := false
	for _, inp := range job.Result.Inputs {
		if inp.Path == inputPath || (inp.CanonicalPath != nil && *inp.CanonicalPath == inputPath) {
			matchedInput = true
			break
		}
	}
	if !matchedInput {
		return false
	}

	// Check provenance.reference when present (or fail if params.ref was set without provenance.reference).
	var refRecord *jobFileRecord
	if prov, ok := job.Result.Provenance.(map[string]any); ok {
		if rawRef, exists := prov["reference"]; exists && rawRef != nil {
			refMap, ok := rawRef.(map[string]any)
			if !ok {
				return false
			}
			rp, _ := refMap["path"].(string)
			fp, _ := refMap["fingerprint"].(string)
			if rp == "" || fp == "" {
				return false
			}
			refRecord = &jobFileRecord{Path: rp, Fingerprint: fp}
		}
	}
	if refRecord == nil {
		if refParam, ok := job.Params["ref"].(string); ok && refParam != "" {
			return false
		}
	} else if !matchesWGSEFP1(ctx, *refRecord, roots, finishedTS, true) {
		return false
	}

	for _, inp := range job.Result.Inputs {
		if !matchesWGSEFP1(ctx, inp, roots, finishedTS, false) {
			return false
		}
	}
	for _, out := range job.Result.Outputs {
		if out.Artifact != nil && out.Artifact.Retained != nil && !*out.Artifact.Retained {
			continue
		}
		if !matchesWGSEFP1(ctx, out, roots, finishedTS, false) {
			return false
		}
	}
	return true
}

func matchesWGSEFP1(ctx context.Context, record jobFileRecord, roots []string, finished parsedJobTimestamp, isRef bool) bool {
	return matchesWGSEFP1WithExact(ctx, record, roots, nil, finished, isRef)
}

func matchesWGSEFP1WithExact(ctx context.Context, record jobFileRecord, roots []string, exactAllowed map[string]struct{}, finished parsedJobTimestamp, isRef bool) bool {
	if !wgseFP1Re.MatchString(record.Fingerprint) {
		return false
	}
	checked := checkJobFileRecordWithExact(record, roots, exactAllowed, !isRef)
	if checked.state != "available" || checked.onlineOnly {
		return false
	}
	if record.Index != "" {
		idxChecked := checkJobFileRecordWithExact(jobFileRecord{Path: record.Index}, roots, exactAllowed, false)
		if idxChecked.state != "available" || fileTimeAfterReceipt(idxChecked.identity.MtimeNs, finished) {
			return false
		}
	}

	openRoots := roots
	if len(roots) > 0 && len(exactAllowed) > 0 {
		inRoot := false
		for _, r := range roots {
			if pathInsideRoot(r, checked.resolved) {
				inRoot = true
				break
			}
		}
		if !inRoot {
			if _, ok := exactAllowed[library.PathKey(checked.resolved)]; ok {
				openRoots = []string{filepath.Dir(checked.resolved)}
			}
		}
	}
	f, before, _, err := openConfinedRegularFile(ctx, checked.resolved, openRoots, false, nil)
	if err != nil {
		return false
	}
	defer f.Close()

	if !isRef {
		var recordedNs int64
		var hasRecorded bool
		if record.Mtime != nil {
			recordedNs, hasRecorded = recordedTimeNs(*record.Mtime)
		}
		if record.SizeBytes == nil || before.Size != *record.SizeBytes || !matchesRecordedMtime(before.MtimeNs, recordedNs, hasRecorded) {
			return false
		}
	}

	fingerprint, ok := pinnedWGSEFP1(ctx, f, before)
	return ok && fingerprint == record.Fingerprint
}

// savedFileMatchesReceipt reports whether the file checked against record still has
// the content that the job recorded: size and time alone can be restored after an
// edit. A record without a fingerprint has only those to go by.
func savedFileMatchesReceipt(ctx context.Context, record jobFileRecord, checked checkedFileResult, roots []string) bool {
	if record.Fingerprint == "" {
		return true
	}
	f, opened, _, err := openConfinedRegularFile(ctx, checked.resolved, roots, false, nil)
	if err != nil {
		return false
	}
	defer f.Close()
	if !fileIdentityEqual(opened, checked.identity) {
		return false
	}
	fingerprint, ok := pinnedWGSEFP1(ctx, f, opened)
	return ok && fingerprint == record.Fingerprint
}

// pinnedWGSEFP1 fingerprints an open file, if it stays unchanged meanwhile.
func pinnedWGSEFP1(ctx context.Context, f *os.File, before FileIdentity) (string, bool) {
	size := before.Size
	blockLen := int64(wgseFP1BlockBytes)
	offsets := []int64{0}
	if size <= 3*blockLen {
		blockLen = size
	} else {
		offsets = []int64{0, (size - blockLen) / 2, size - blockLen}
	}

	buf := make([]byte, blockLen)
	h := sha256.New()
	_, _ = fmt.Fprintf(h, "wgse-fp1\x00%d\x00", size)

	var failed bool
	scopeErr := dataless.WithoutRecall(func() error {
		for _, off := range offsets {
			if ctx.Err() != nil {
				failed = true
				return nil
			}
			if blockLen > 0 {
				if _, err := f.Seek(off, io.SeekStart); err != nil {
					failed = true
					return nil
				}
				if _, err := io.ReadFull(f, buf); err != nil {
					failed = true
					return nil
				}
				h.Write(buf)
			}
		}
		after, err := fileHandleIdentity(f)
		if err != nil || after.CtimeNs != before.CtimeNs || after.Size != before.Size {
			failed = true
		}
		return nil
	})
	if scopeErr != nil || failed {
		return "", false
	}
	return "wgse-fp1:" + hex.EncodeToString(h.Sum(nil)), true
}

// projectSavedArtifactForRemote returns a remote-safe projection of a saved report
// or variant page, guaranteeing zero host filesystem paths are exposed to remote sessions.
func projectSavedArtifactForRemote(res jobs.LookupResult) map[string]any {
	switch res := res.(type) {
	case *jobs.VariantPage:
		out := map[string]any{"rows": res.Rows, "next_cursor": res.NextCursor}
		if res.Disclaimer != nil {
			out["disclaimer"] = *res.Disclaimer
		}
		return out
	case jobs.LookupDocument:
		if projected, ok := redactReportValueForRemote(map[string]any(res)).(map[string]any); ok {
			return projected
		}
	}
	return map[string]any{}
}

func redactReportValueForRemote(v any) any {
	switch val := v.(type) {
	case map[string]any:
		out := make(map[string]any, len(val))
		for k, child := range val {
			switch k {
			case "path", "canonical_path", "location":
				continue
			case "manifest", "file":
				if s, ok := child.(string); ok {
					if isLocalAbsolutePath(s) || strings.ContainsAny(s, `/\`) {
						continue
					}
				}
			}
			out[k] = redactReportValueForRemote(child)
		}
		return out
	case []any:
		out := make([]any, len(val))
		for i, item := range val {
			out[i] = redactReportValueForRemote(item)
		}
		return out
	default:
		return v
	}
}

// writeRemoteSavedArtifactError writes a fixed, path-free HTTP error for remote saved-artifact
// lookups so Python error messages interpolating host paths never reach remote sessions.
func writeRemoteSavedArtifactError(w http.ResponseWriter, err error, jobServerErrorShape bool) {
	var reqErr *jobs.RequestError
	if errors.As(err, &reqErr) && reqErr != nil {
		switch reqErr.Code {
		case "online_only", defaultDesktopPolicy.OnlineOnlyRefusalCode():
			writeHTTPError(w, &auth.HTTPError{
				Status:  defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus(),
				Code:    defaultDesktopPolicy.OnlineOnlyRefusalCode(),
				Message: "Make this file available on the host device first.",
			}, jobServerErrorShape)
			return
		case "file_changed":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Code: "file_changed", Message: "The saved file changed after this job finished."}, jobServerErrorShape)
			return
		case "path_not_allowed", "forbidden", "not_regular":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: "The saved file is no longer accessible."}, jobServerErrorShape)
			return
		case "too_large":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Code: "too_large", Message: "The saved file is too large to read."}, jobServerErrorShape)
			return
		case "query_limit":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "query_limit", Message: "Variant query exceeded its scan budget. Try a narrower filter."}, jobServerErrorShape)
			return
		case "no_section":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Code: "no_section", Message: "The requested report section was not found."}, jobServerErrorShape)
			return
		case "no_report":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Code: "no_report", Message: "This job has no readable saved report."}, jobServerErrorShape)
			return
		case "not_found":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Code: "not_found", Message: "The saved file was moved or deleted."}, jobServerErrorShape)
			return
		case "unreadable":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Code: "unreadable", Message: "The saved file could not be read."}, jobServerErrorShape)
			return
		case "unsupported_format":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotImplemented, Code: "unsupported_format", Message: "This saved artifact format is not supported for lookup."}, jobServerErrorShape)
			return
		case "usage":
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "The saved file could not be read or the query parameters are invalid."}, jobServerErrorShape)
			return
		default:
			status := reqErr.Status
			if status < 400 || status >= 600 {
				status = http.StatusInternalServerError
			}
			writeHTTPError(w, &auth.HTTPError{Status: status, Code: reqErr.Code, Message: "Could not read the saved artifact."}, jobServerErrorShape)
			return
		}
	}
	writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Code: "internal", Message: "Could not read the saved artifact."}, jobServerErrorShape)
}
