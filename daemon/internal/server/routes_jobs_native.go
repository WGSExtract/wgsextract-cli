package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

const (
	maxJobWaitSeconds            = 600.0
	nextLogPreviewTail           = 200
	nextLogPreviewMaxBytes int64 = 262144
)

var (
	v1JobCancelRe    = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/cancel$`)
	v1JobIDRe        = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)$`)
	v1JobEventsIDRe  = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/events$`)
	v1JobLogIDRe     = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/log$`)
	v1JobHistoryIDRe = regexp.MustCompile(`^/v1/job-history/([A-Za-z0-9-]+)$`)
)

func (s *Server) sseOptions(redactRemote bool) jobs.SSEOptions {
	return jobs.SSEOptions{
		Keepalive:    s.cfg.SSEKeepalive,
		WriteTimeout: s.cfg.SSEWriteTimeout,
		RedactRemote: redactRemote,
	}
}

func (s *Server) sseContext(r *http.Request, ws workspaceSnapshot) (context.Context, context.CancelFunc) {
	// Derive from r.Context() (which carries client disconnect + remote session revocation)
	// and link ws.ctx (which carries workspace switch cancellation AND server shutdown).
	// Never holds s.workspaceMu (#2648).
	ctx, cancel := context.WithCancel(r.Context())
	parent := ws.ctx
	if parent == nil {
		parent = s.serverCtx
	}
	stop := context.AfterFunc(parent, cancel)
	return ctx, func() {
		stop()
		cancel()
	}
}

func writeJobsError(w http.ResponseWriter, err error, jobServerReq bool) {
	var reqErr *jobs.RequestError
	if errors.As(err, &reqErr) && reqErr != nil {
		if reqErr.OnlineOnly != nil {
			writeJSON(w, reqErr.Status, reqErr.ToPayload())
			return
		}
		writeHTTPError(w, &auth.HTTPError{
			Status:  reqErr.Status,
			Code:    reqErr.Code,
			Message: reqErr.Message,
		}, jobServerReq)
		return
	}
	writeHTTPError(w, &auth.HTTPError{
		Status:  http.StatusInternalServerError,
		Code:    "internal",
		Message: "Internal server error.",
	}, jobServerReq)
}

func queryFlag(r *http.Request, name string) bool {
	vals := r.URL.Query()[name]
	if len(vals) == 0 {
		return false
	}
	switch strings.ToLower(vals[len(vals)-1]) {
	case "1", "true", "yes":
		return true
	default:
		return false
	}
}

func parseWaitSeconds(r *http.Request) (time.Duration, *auth.HTTPError) {
	vals := r.URL.Query()["wait"]
	if len(vals) == 0 {
		return 0, nil
	}
	raw := vals[len(vals)-1]
	sec, err := strconv.ParseFloat(raw, 64)
	if err != nil || math.IsNaN(sec) || math.IsInf(sec, 0) {
		return 0, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "wait must be a number of seconds.",
		}
	}
	if sec < 0 {
		sec = 0
	}
	if sec > maxJobWaitSeconds {
		sec = maxJobWaitSeconds
	}
	return time.Duration(sec * float64(time.Second)), nil
}

func parseLastEventID(r *http.Request) int64 {
	raw := strings.TrimSpace(r.Header.Get("Last-Event-ID"))
	if raw == "" || !lastEventIDRe.MatchString(raw) {
		return 0
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || v < 0 {
		return 0
	}
	return v
}

// handleNativeV1Jobs serves supported /v1/jobs* and /v1/job-history* operations directly from
// the workspace's native Go JobManager when configured. Returns false for any route, method,
// or query combination not implemented natively (such as POST /v1/jobs/analysis-batch or
// GET /v1/jobs?source=...) so existing handlers and upstream proxying stay intact.
func (s *Server) handleNativeV1Jobs(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) bool {
	ws := s.snapshotWorkspace()
	mgr := ws.nativeJobs
	if mgr == nil {
		return false
	}
	pathname := r.URL.Path
	method := r.Method

	// Global job SSE stream: checked before v1JobIDRe since "events" matches [A-Za-z0-9-]+.
	if pathname == "/v1/jobs/events" {
		if method != http.MethodGet {
			return false
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		sseCtx, cancel := s.sseContext(r, ws)
		defer cancel()
		sub := mgr.SubscribeGlobal(true)
		_ = jobs.WriteGlobalSSE(sseCtx, w, sub, s.sseOptions(false))
		return true
	}

	if pathname == "/v1/jobs" {
		if method != http.MethodGet {
			return false
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		if r.URL.Query().Has("source") {
			if ws.upstream != nil {
				return false
			}
			s.handleNativeV1SourceJobs(w, r, ws, mgr)
			return true
		}
		status := r.URL.Query().Get("status")
		if queryFlag(r, "detail") {
			includeInputs := r.Header.Get("X-WGSE-Job-Inputs") == "1"
			writeJSON(w, http.StatusOK, map[string]any{
				"jobs": mgr.Details(status, includeInputs),
			})
			return true
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"jobs": mgr.Summaries(status),
		})
		return true
	}

	if m := v1JobCancelRe.FindStringSubmatch(pathname); m != nil {
		if method != http.MethodPost {
			return false
		}
		// Drain optional empty or JSON-object body cleanly.
		raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}, true)
			return true
		}
		if int64(len(raw)) > s.cfg.MaxBodyBytes {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}, true)
			return true
		}
		if _, herr := parseJSONObjectPreserveNumbers(raw); herr != nil {
			writeHTTPError(w, herr, true)
			return true
		}
		snap, err := mgr.Cancel(m[1], true)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		status := http.StatusAccepted
		if snap.Done() {
			status = http.StatusOK
		}
		writeJSON(w, status, snap.View(jobs.ViewOptions{
			Full: queryFlag(r, "full"),
		}))
		return true
	}

	if m := v1JobEventsIDRe.FindStringSubmatch(pathname); m != nil {
		if method != http.MethodGet {
			return false
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		sub, err := mgr.SubscribeJob(m[1], parseLastEventID(r))
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		sseCtx, cancel := s.sseContext(r, ws)
		defer cancel()
		_ = jobs.WriteJobSSE(sseCtx, w, sub, s.sseOptions(false))
		return true
	}

	if m := v1JobLogIDRe.FindStringSubmatch(pathname); m != nil {
		if method != http.MethodGet && method != http.MethodHead {
			return false
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		s.serveNativeV1JobLog(w, r, mgr, m[1])
		return true
	}

	if m := v1JobIDRe.FindStringSubmatch(pathname); m != nil {
		// Never intercept reserved sub-routes such as POST /v1/jobs/analysis-batch.
		if m[1] == "analysis-batch" || m[1] == "events" {
			return false
		}
		if method != http.MethodGet && method != http.MethodDelete {
			return false
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		switch method {
		case http.MethodGet:
			waitDur, herr := parseWaitSeconds(r)
			if herr != nil {
				writeHTTPError(w, herr, true)
				return true
			}
			var (
				snap *jobs.JobSnapshot
				err  error
			)
			if waitDur > 0 {
				waitCtx, cancel := s.sseContext(r, ws)
				defer cancel()
				snap, err = mgr.Wait(waitCtx, m[1], waitDur)
			} else {
				snap, err = mgr.Get(m[1])
			}
			if err != nil {
				if errors.Is(err, context.Canceled) {
					return true
				}
				writeJobsError(w, err, true)
				return true
			}
			writeJSON(w, http.StatusOK, snap.View(jobs.ViewOptions{
				Full:              queryFlag(r, "full"),
				IncludeInvocation: r.Header.Get("X-WGSE-Job-Invocation") == "1",
				IncludeInputs:     r.Header.Get("X-WGSE-Job-Inputs") == "1",
			}))
			return true
		case http.MethodDelete:
			snap, err := mgr.Cancel(m[1], true)
			if err != nil {
				writeJobsError(w, err, true)
				return true
			}
			status := http.StatusAccepted
			if snap.Done() {
				status = http.StatusOK
			}
			writeJSON(w, status, snap.View(jobs.ViewOptions{
				Full: queryFlag(r, "full"),
			}))
			return true
		}
	}

	if pathname == "/v1/job-history" && method == http.MethodGet {
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		writeJSON(w, http.StatusOK, mgr.HistoryUsage())
		return true
	}

	if pathname == "/v1/job-history/remove" && method == http.MethodPost {
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job history removal does not accept query parameters.", Code: "usage"}, true)
			return true
		}
		raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}, true)
			return true
		}
		if int64(len(raw)) > s.cfg.MaxBodyBytes {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}, true)
			return true
		}
		var body map[string]any
		if err := json.Unmarshal(raw, &body); err != nil || body == nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a JSON object with either 'ids' or 'all_finished': true.", Code: "usage"}, true)
			return true
		}
		for k := range body {
			if k != "ids" && k != "all_finished" {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a JSON object with either 'ids' or 'all_finished': true.", Code: "usage"}, true)
				return true
			}
		}
		_, hasIDs := body["ids"]
		_, hasAll := body["all_finished"]
		if hasIDs == hasAll {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Specify either a non-empty 'ids' list or 'all_finished': true.", Code: "usage"}, true)
			return true
		}
		var removed []string
		if hasAll {
			allVal, ok := body["all_finished"].(bool)
			if !ok || !allVal {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "'all_finished' must be true when provided.", Code: "usage"}, true)
				return true
			}
			removed, err = mgr.RemoveHistory(nil, true, false)
		} else {
			rawList, ok := body["ids"].([]any)
			if !ok {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "'ids' must be a list of job IDs.", Code: "usage"}, true)
				return true
			}
			ids := make([]string, 0, len(rawList))
			for _, item := range rawList {
				str, ok := item.(string)
				if !ok {
					writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job ID.", Code: "invalid_job_id"}, true)
					return true
				}
				ids = append(ids, str)
			}
			removed, err = mgr.RemoveHistory(ids, false, false)
		}
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		writeJSON(w, http.StatusOK, map[string]any{"removed": removed})
		return true
	}

	if m := v1JobHistoryIDRe.FindStringSubmatch(pathname); m != nil && method == http.MethodDelete {
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job history removal does not accept query parameters.", Code: "usage"}, true)
			return true
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		removed, err := mgr.RemoveHistory([]string{m[1]}, false, true)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		writeJSON(w, http.StatusOK, map[string]any{"removed": removed})
		return true
	}

	return false
}

// handleNativeNextJobs serves /api/next/jobs* directly from the workspace's native Go JobManager
// when configured, enforcing explicit remote field allowlists across list, detail, and both
// live and replayed SSE streams, plus workspace-bound cancellation and bounded Next log previews.
func (s *Server) handleNativeNextJobs(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	ws := s.snapshotWorkspace()
	mgr := ws.nativeJobs
	if mgr == nil {
		return false
	}
	pathname := r.URL.Path
	method := r.Method
	local := info.desktopAuthenticated && auth.IsLocalDesktopRequest(r, info.listenPort)

	if pathname == "/api/next/jobs" {
		if method != http.MethodGet || r.URL.Query().Has("source") {
			return false
		}
		status := r.URL.Query().Get("status")
		if local {
			writeJSON(w, http.StatusOK, map[string]any{
				"jobs": mgr.Details(status, true),
			})
		} else {
			writeJSON(w, http.StatusOK, map[string]any{
				"jobs": mgr.RemoteDetails(status),
			})
		}
		return true
	}

	// Global SSE stream: check BEFORE nextJobActionRe since "events" matches [A-Za-z0-9-]+.
	if pathname == "/api/next/jobs/events" {
		if method != http.MethodGet {
			return false
		}
		sseCtx, cancel := s.sseContext(r, ws)
		defer cancel()
		sub := mgr.SubscribeGlobal(true)
		_ = jobs.WriteGlobalSSE(sseCtx, w, sub, s.sseOptions(!local))
		return true
	}

	am := nextJobActionRe.FindStringSubmatch(pathname)
	if am == nil {
		return false
	}
	jobID, action := am[1], am[2]
	if jobID == "analysis-batch" {
		return false
	}

	switch action {
	case "":
		if method == http.MethodDelete {
			if !local {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
				return true
			}
			snap, err := mgr.Cancel(jobID, true)
			if err != nil {
				writeJobsError(w, err, false)
				return true
			}
			status := http.StatusAccepted
			if snap.Done() {
				status = http.StatusOK
			}
			writeJSON(w, status, snap.View(jobs.ViewOptions{
				Full:              queryFlag(r, "full"),
				IncludeInvocation: true,
				IncludeInputs:     true,
			}))
			return true
		}
		if method != http.MethodGet {
			return false
		}
		snap, err := mgr.Get(jobID)
		if err != nil {
			writeJobsError(w, err, false)
			return true
		}
		if local {
			writeJSON(w, http.StatusOK, snap.View(jobs.ViewOptions{
				Full:              queryFlag(r, "full"),
				IncludeInvocation: true,
				IncludeInputs:     true,
			}))
		} else {
			writeJSON(w, http.StatusOK, snap.View(jobs.ViewOptions{
				RedactRemote: true,
			}))
		}
		return true

	case "events":
		if method != http.MethodGet {
			return false
		}
		sub, err := mgr.SubscribeJob(jobID, parseLastEventID(r))
		if err != nil {
			writeJobsError(w, err, false)
			return true
		}
		sseCtx, cancel := s.sseContext(r, ws)
		defer cancel()
		_ = jobs.WriteJobSSE(sseCtx, w, sub, s.sseOptions(!local))
		return true

	case "log":
		if method != http.MethodGet {
			return false
		}
		if !local {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job logs are only available on this computer.", Code: "desktop_only"}, false)
			return true
		}
		s.serveNativeNextLogPreview(w, ws, mgr, jobID)
		return true

	default:
		// coverage, report, variants still fall through to existing handlers/proxy.
		return false
	}
}

func (s *Server) serveNativeNextLogPreview(w http.ResponseWriter, ws workspaceSnapshot, mgr *jobs.Manager, jobID string) {
	ticket := s.logTicket(jobID, s.logTicketScope(ws))
	headerSent := false
	err := mgr.StreamLog(jobID, nextLogPreviewTail, nextLogPreviewMaxBytes, func(truncated bool) {
		headerSent = true
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-WGSE-Full-Log", "/next-job-log/"+jobID+"/"+ticket)
		if truncated {
			w.Header().Set("X-WGSE-Log-Truncated", "1")
		} else {
			w.Header().Set("X-WGSE-Log-Truncated", "0")
		}
		w.WriteHeader(http.StatusOK)
	}, w)
	if err != nil && !headerSent {
		writeJobsError(w, err, false)
	}
}

func (s *Server) streamNativeFullLogDownload(w http.ResponseWriter, mgr *jobs.Manager, jobID string) {
	headerSent := false
	err := mgr.StreamLog(jobID, 0, 0, func(truncated bool) {
		headerSent = true
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Disposition", `attachment; filename="`+jobID+`.log"`)
		if truncated {
			w.Header().Set("X-WGSE-Log-Truncated", "1")
		} else {
			w.Header().Set("X-WGSE-Log-Truncated", "0")
		}
		w.WriteHeader(http.StatusOK)
	}, w)
	if err != nil && !headerSent {
		writeJobsError(w, err, false)
	}
}

func (s *Server) serveNativeV1JobLog(w http.ResponseWriter, r *http.Request, mgr *jobs.Manager, jobID string) {
	q := r.URL.Query()
	if q.Has("raw") || r.Method == http.MethodHead {
		if len(q) != 1 || len(q["raw"]) != 1 || q["raw"][0] != "1" {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "Raw log requests accept only raw=1.",
			}, true)
			return
		}
		s.serveNativeRawLog(w, r, mgr, jobID)
		return
	}

	tail := 200
	if rawTail := q.Get("tail"); rawTail != "" {
		v, err := strconv.Atoi(rawTail)
		if err != nil || v < 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "tail and max_bytes must be nonnegative integers."}, true)
			return
		}
		tail = v
	}
	var maxBytes int64
	if rawMax := q.Get("max_bytes"); rawMax != "" {
		v, err := strconv.ParseInt(rawMax, 10, 64)
		if err != nil || v < 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "tail and max_bytes must be nonnegative integers."}, true)
			return
		}
		maxBytes = v
	}

	headerSent := false
	err := mgr.StreamLog(jobID, tail, maxBytes, func(truncated bool) {
		headerSent = true
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		if truncated {
			w.Header().Set("X-WGSE-Log-Truncated", "1")
		} else {
			w.Header().Set("X-WGSE-Log-Truncated", "0")
		}
		w.WriteHeader(http.StatusOK)
	}, w)
	if err != nil && !headerSent {
		writeJobsError(w, err, true)
	}
}

func (s *Server) serveNativeRawLog(w http.ResponseWriter, r *http.Request, mgr *jobs.Manager, jobID string) {
	f, _, err := mgr.OpenLogFile(jobID)
	if err != nil {
		writeJobsError(w, err, true)
		return
	}
	var (
		version string
		content io.ReadSeeker
	)
	if f == nil {
		version = "(0, 0, 0, 0)"
		content = bytes.NewReader(nil)
	} else {
		defer f.Close()
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			writeJobsError(w, merr, true)
			return
		}
		version = fmt.Sprintf("(%d, %d, %d, %d)", meta.Dev, meta.Ino, meta.Size, meta.MtimeNs)
		content = f
	}
	sum := sha256.Sum256([]byte(version))
	etag := `"` + hex.EncodeToString(sum[:]) + `"`

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("ETag", etag)
	http.ServeContent(w, r, jobID+".log", time.Time{}, content)
}

var nativeGuidedOperations = map[string]struct{}{
	"ancestry/admixture":  {},
	"extract/hirisplex-s": {},
	"lineage/y":           {},
	"lineage/mt":          {},
	"bam/to-cram":         {},
	"bam/to-bam":          {},
	"reads/sort":          {},
	"bam/unalign":         {},
	"bam/to-ubam":         {},
	"reads/subset":        {},
	"reads/extract":       {},
	"consensus/dfasta":    {},
}

func (s *Server) handleNativeV1SourceJobs(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, mgr *jobs.Manager) {
	q := r.URL.Query()
	sources := q["source"]
	if len(q) != 1 || len(sources) != 1 || sources[0] == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected one absolute source path."}, true)
		return
	}
	roots, herr := s.allowedPathsWithSnapshot(r.Context(), ws)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	sourceCheck := checkJobFileRecord(jobFileRecord{Path: sources[0]}, roots, false)
	if sourceCheck.state == "denied" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: "Source is outside allowed folders."}, true)
		return
	}
	if sourceCheck.state != "available" || sourceCheck.onlineOnly {
		writeJSON(w, http.StatusOK, map[string]any{"jobs": []any{}})
		return
	}

	summaries := mgr.Summaries(string(jobs.StatusSucceeded))
	found := make([]map[string]any, 0)
	seen := make(map[string]struct{}, len(nativeGuidedOperations))
	for _, summary := range summaries {
		if _, ok := nativeGuidedOperations[summary.Op]; !ok {
			continue
		}
		if _, dup := seen[summary.Op]; dup {
			continue
		}
		jobSnap, jerr := s.readJobSnapshotWithSnapshot(r.Context(), ws, summary.ID, true)
		if jerr != nil || jobSnap == nil || jobSnap.Status != "succeeded" || jobSnap.Result == nil {
			continue
		}
		if !isGuidedSourceMatch(r.Context(), jobSnap, sourceCheck.resolved, roots) {
			continue
		}
		seen[summary.Op] = struct{}{}
		finished := jobSnap.Finished
		if finished == "" {
			finished = summary.Created
		}
		found = append(found, map[string]any{
			"id":       summary.ID,
			"op":       summary.Op,
			"status":   "succeeded",
			"created":  summary.Created,
			"finished": finished,
		})
		if len(seen) == len(nativeGuidedOperations) {
			break
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"jobs": found})
}

func isGuidedSourceMatch(ctx context.Context, job *jobSnapshot, resolvedSource string, roots []string) bool {
	if job.Params == nil || job.Result == nil {
		return false
	}
	if s, ok := job.Params["sample"].(string); ok && strings.TrimSpace(s) != "" {
		return false
	}
	if job.Op == "bam/to-cram" || job.Op == "bam/to-bam" {
		if r, _ := job.Params["region"].(string); r != "" {
			return false
		}
		if g, _ := job.Params["gene"].(string); g != "" {
			return false
		}
	}
	if job.Op == "reads/extract" {
		if r, _ := job.Params["region"].(string); r != "ymt" {
			return false
		}
	}
	inputFields := []string{"input"}
	if job.Op == "bam/to-ubam" {
		if inp, _ := job.Params["input"].(string); inp == "" {
			if r2, _ := job.Params["r2"].(string); r2 != "" {
				inputFields = []string{"r1", "r2"}
			} else {
				inputFields = []string{"r1"}
			}
		}
	}
	matchedSource := false
	resolvedInputs := make([]string, 0, len(inputFields))
	for _, field := range inputFields {
		p, _ := job.Params[field].(string)
		if p == "" {
			return false
		}
		chk := checkJobFileRecord(jobFileRecord{Path: p}, roots, false)
		if chk.state != "available" || chk.onlineOnly {
			return false
		}
		resolvedInputs = append(resolvedInputs, chk.resolved)
		if sameCanonicalPath(chk.resolved, resolvedSource) {
			matchedSource = true
		}
	}
	if !matchedSource {
		return false
	}
	finishedTime, err := time.Parse(time.RFC3339Nano, job.Finished)
	if err != nil {
		finishedTime = time.Now()
	}
	for _, inpPath := range resolvedInputs {
		matchedRec := false
		for _, rec := range job.Result.Inputs {
			chk := checkJobFileRecord(rec, roots, true)
			if chk.state == "available" && sameCanonicalPath(chk.resolved, inpPath) && matchesWGSEFP1(ctx, rec, roots, finishedTime, false) {
				matchedRec = true
				break
			}
		}
		if !matchedRec {
			return false
		}
	}
	foundOutput := false
	for _, outRec := range job.Result.Outputs {
		if outRec.Artifact != nil && outRec.Artifact.Retained != nil && !*outRec.Artifact.Retained {
			continue
		}
		chk := checkJobFileRecord(outRec, roots, true)
		if chk.state != "available" || chk.onlineOnly {
			return false
		}
		for _, inpPath := range resolvedInputs {
			if sameCanonicalPath(chk.resolved, inpPath) {
				return false
			}
		}
		if !matchesWGSEFP1(ctx, outRec, roots, finishedTime, false) {
			return false
		}
		foundOutput = true
	}
	return foundOutput
}
