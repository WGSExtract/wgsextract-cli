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
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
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
	owner := s.acquireRequestWorkspace(w, true)
	if owner == nil {
		return true
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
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
		offset, limit, paged, perr := parseListPagination(r)
		if perr != nil {
			writeHTTPError(w, perr, true)
			return true
		}
		if queryFlag(r, "detail") {
			includeInputs := r.Header.Get("X-WGSE-Job-Inputs") == "1"
			items, _ := mgr.DetailsPage(status, includeInputs, offset, limit)
			writeJSONWithETag(w, r, http.StatusOK, DetailedJobs{Jobs: items})
			return true
		}
		items, _ := slicePage(mgr.Summaries(status), offset, limit, paged)
		writeJSONWithETag(w, r, http.StatusOK, Jobs{Jobs: items})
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
		writeJSON(w, http.StatusOK, JobHistoryRemoved{Removed: removed})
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
		writeJSON(w, http.StatusOK, JobHistoryRemoved{Removed: removed})
		return true
	}

	return false
}

// handleNativeNextJobs serves /api/next/jobs* directly from the workspace's native Go JobManager
// when configured, enforcing explicit remote field allowlists across list, detail, and both
// live and replayed SSE streams, plus workspace-bound cancellation and bounded Next log previews.
func (s *Server) handleNativeNextJobs(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return true
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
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
		offset, limit, _, perr := parseListPagination(r)
		if perr != nil {
			writeHTTPError(w, perr, false)
			return true
		}
		if local {
			items, hasMore := mgr.DetailsPage(status, true, offset, limit)
			writeJSONWithETag(w, r, http.StatusOK, map[string]any{
				"jobs":     items,
				"complete": status == "" && !hasMore && offset == 0,
			})
		} else {
			items, _ := mgr.RemoteDetailsPage(status, offset, limit)
			writeJSONWithETag(w, r, http.StatusOK, map[string]any{
				"jobs": items,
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
		s.serveNativeNextLogPreview(w, r, ws, mgr, jobID)
		return true

	default:
		// coverage, report, variants still fall through to existing handlers/proxy.
		return false
	}
}

func parseOpenByteRange(raw string) (int64, bool) {
	trimmed := strings.TrimSpace(raw)
	if !strings.HasPrefix(trimmed, "bytes=") {
		return 0, false
	}
	spec := strings.TrimPrefix(trimmed, "bytes=")
	if !strings.HasSuffix(spec, "-") || strings.Contains(spec, ",") {
		return 0, false
	}
	startStr := strings.TrimSuffix(spec, "-")
	if startStr == "" {
		return 0, false
	}
	v, err := strconv.ParseInt(startStr, 10, 64)
	if err != nil || v < 0 {
		return 0, false
	}
	return v, true
}

func parseListPagination(r *http.Request) (offset, limit int, paged bool, herr *auth.HTTPError) {
	q := r.URL.Query()
	if rawOffset := q.Get("offset"); rawOffset != "" {
		v, err := strconv.Atoi(rawOffset)
		if err != nil || v < 0 {
			return 0, 0, false, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "limit and offset must be nonnegative integers.",
			}
		}
		offset = v
		paged = true
	}
	if rawLimit := q.Get("limit"); rawLimit != "" {
		v, err := strconv.Atoi(rawLimit)
		if err != nil || v < 0 {
			return 0, 0, false, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "limit and offset must be nonnegative integers.",
			}
		}
		limit = v
		paged = true
	}
	return offset, limit, paged, nil
}

func slicePage[T any](items []T, offset, limit int, paged bool) ([]T, bool) {
	if !paged {
		return items, false
	}
	total := len(items)
	if offset >= total {
		return []T{}, false
	}
	end := total
	if limit > 0 && limit < total-offset {
		end = offset + limit
	}
	return items[offset:end], end < total
}

func matchesETag(ifNoneMatch, etag string) bool {
	if ifNoneMatch == "" || etag == "" {
		return false
	}
	cleanTarget := strings.TrimPrefix(strings.TrimSpace(etag), "W/")
	for _, part := range strings.Split(ifNoneMatch, ",") {
		cand := strings.TrimSpace(part)
		if cand == "*" {
			return true
		}
		if strings.TrimPrefix(cand, "W/") == cleanTarget {
			return true
		}
	}
	return false
}

func writeJSONWithETag(w http.ResponseWriter, r *http.Request, status int, payload any) {
	raw, err := json.Marshal(payload)
	if err != nil {
		writeJSON(w, status, payload)
		return
	}
	sum := sha256.Sum256(raw)
	etag := `"` + hex.EncodeToString(sum[:16]) + `"`
	w.Header().Set("ETag", etag)
	w.Header().Set("Cache-Control", "no-store")
	if matchesETag(r.Header.Get("If-None-Match"), etag) {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_, _ = w.Write(raw)
}

func (s *Server) serveNativeNextLogPreview(w http.ResponseWriter, r *http.Request, ws workspaceSnapshot, mgr *jobs.Manager, jobID string) {
	ticket := s.logTicket(jobID, s.logTicketScope(ws))
	fullLogHeader := "/next-job-log/" + jobID + "/" + ticket
	if rawRange := r.Header.Get("Range"); rawRange != "" {
		from, ok := parseOpenByteRange(rawRange)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusRequestedRangeNotSatisfiable,
				Code:    "invalid_range",
				Message: "Expected Range: bytes=<offset>-",
			}, false)
			return
		}
		sinceGeneration := strings.TrimSpace(r.Header.Get("X-WGSE-Log-Generation"))
		if sinceGeneration == "" {
			sinceGeneration = strings.TrimSpace(r.URL.Query().Get("since_generation"))
		}
		if sinceGeneration == "" {
			if rawIfRange := strings.TrimSpace(r.Header.Get("If-Range")); rawIfRange != "" {
				sinceGeneration = strings.Trim(rawIfRange, `"`)
			}
		}
		headerSent := false
		err := mgr.StreamLogRange(jobID, from, nextLogPreviewTail, nextLogPreviewMaxBytes, sinceGeneration, func(meta jobs.LogStreamMeta) {
			headerSent = true
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("Accept-Ranges", "bytes")
			w.Header().Set("X-WGSE-Full-Log", fullLogHeader)
			w.Header().Set("X-WGSE-Log-Offset", strconv.FormatInt(meta.End, 10))
			if meta.Generation != "" {
				w.Header().Set("X-WGSE-Log-Generation", meta.Generation)
			}
			if meta.Reset {
				w.Header().Set("Content-Type", "text/plain; charset=utf-8")
				if meta.Truncated {
					w.Header().Set("X-WGSE-Log-Truncated", "1")
				} else {
					w.Header().Set("X-WGSE-Log-Truncated", "0")
				}
				w.WriteHeader(http.StatusOK)
				return
			}
			if from >= meta.End {
				w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", meta.Size))
				w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
				return
			}
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", meta.Start, meta.End-1, meta.Size))
			if meta.Truncated {
				w.Header().Set("X-WGSE-Log-Truncated", "1")
			} else {
				w.Header().Set("X-WGSE-Log-Truncated", "0")
			}
			w.WriteHeader(http.StatusPartialContent)
		}, w)
		if err != nil {
			if headerSent {
				panic(http.ErrAbortHandler)
			}
			writeJobsError(w, err, false)
		}
		return
	}
	headerSent := false
	err := mgr.StreamLogPreview(jobID, nextLogPreviewTail, nextLogPreviewMaxBytes, func(meta jobs.LogStreamMeta) {
		headerSent = true
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Accept-Ranges", "bytes")
		w.Header().Set("X-WGSE-Full-Log", fullLogHeader)
		w.Header().Set("X-WGSE-Log-Offset", strconv.FormatInt(meta.End, 10))
		if meta.Generation != "" {
			w.Header().Set("X-WGSE-Log-Generation", meta.Generation)
		}
		if meta.Truncated {
			w.Header().Set("X-WGSE-Log-Truncated", "1")
		} else {
			w.Header().Set("X-WGSE-Log-Truncated", "0")
		}
		w.WriteHeader(http.StatusOK)
	}, w)
	if err != nil {
		if headerSent {
			panic(http.ErrAbortHandler)
		}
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
	if err != nil {
		if headerSent {
			panic(http.ErrAbortHandler)
		}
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
		s.serveNativeRawLog(w, r, mgr, jobID, false, true)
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
	err := mgr.StreamLogWithSize(jobID, tail, maxBytes, func(truncated bool, size int64) {
		headerSent = true
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Accept-Ranges", "bytes")
		w.Header().Set("X-WGSE-Log-Offset", strconv.FormatInt(size, 10))
		if truncated {
			w.Header().Set("X-WGSE-Log-Truncated", "1")
		} else {
			w.Header().Set("X-WGSE-Log-Truncated", "0")
		}
		w.WriteHeader(http.StatusOK)
	}, w)
	if err != nil {
		if headerSent {
			panic(http.ErrAbortHandler)
		}
		writeJobsError(w, err, true)
	}
}

func (s *Server) serveNativeRawLog(w http.ResponseWriter, r *http.Request, mgr *jobs.Manager, jobID string, attachment, jobServerErrorShape bool) {
	f, _, err := mgr.OpenLogFile(jobID)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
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
			writeJobsError(w, merr, jobServerErrorShape)
			return
		}
		version = fmt.Sprintf("(%d, %s, %d, %d)", meta.Dev, meta.FileIDText(), meta.Size, meta.MtimeNs)
		content = f
	}
	sum := sha256.Sum256([]byte(version))
	etag := `"` + hex.EncodeToString(sum[:]) + `"`

	w.Header().Set("Content-Type", "application/octet-stream")
	if attachment {
		w.Header().Set("Content-Disposition", artifactDisposition("attachment", jobID+".log"))
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("ETag", etag)
	http.ServeContent(w, r, jobID+".log", time.Time{}, content)
}

var nativeGuidedReportOps = map[string]struct{}{
	"ancestry/admixture": {},
	"report/hirisplex-s": {},
	"lineage/y":          {},
	"lineage/mt":         {},
}

var nativeGuidedCoverageOps = map[string]struct{}{
	"qc/coverage": {},
}

var nativeGuidedInspectionOps = map[string]struct{}{
	"inspect":     {},
	"qc/coverage": {},
}

var nativeGuidedOperations = map[string]struct{}{
	"ancestry/admixture":  {},
	"report/hirisplex-s":  {},
	"lineage/y":           {},
	"lineage/mt":          {},
	"reads/convert":       {},
	"reads/sort":          {},
	"reads/subset":        {},
	"reads/extract":       {},
	"consensus/cfasta":    {},
	"consensus/hfasta":    {},
	"microarray/identify": {},
	"inspect":             {},
	"qc/fastqc":           {},
	"qc/vcf":              {},
	"qc/coverage":         {},
}

func compareGuidedCandidatesDesc(a, b jobs.JobSummary) bool {
	return jobs.CompareSummaryFinishedDesc(a, b)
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
	if len(roots) == 0 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: "Source is outside allowed folders."}, true)
		return
	}
	var exactAllowed map[string]struct{}
	if ws.nativeLibrary != nil && ws.nativeLibrary.MyGenomesRoot() != "" {
		exactAllowed = library.CatalogAllowedInputPaths(r.Context(), ws.nativeLibrary.MyGenomesRoot())
	}
	sourceCheck := checkJobFileRecordWithExact(jobFileRecord{Path: sources[0]}, roots, exactAllowed, false)
	if sourceCheck.state == "denied" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: "path_not_allowed", Message: "Source is outside allowed folders."}, true)
		return
	}
	if sourceCheck.state != "available" || sourceCheck.onlineOnly {
		writeJSON(w, http.StatusOK, map[string]any{"jobs": []any{}})
		return
	}

	rawSummaries := mgr.Summaries(string(jobs.StatusSucceeded))
	candidates := make([]jobs.JobSummary, 0, len(rawSummaries))
	for _, summary := range rawSummaries {
		if _, ok := nativeGuidedOperations[summary.Op]; ok {
			candidates = append(candidates, summary)
		}
	}
	// Match Python job_history.guided_candidates: rank by finished DESC, job_id DESC
	// before deduplicating per operation so the latest completed run wins.
	sort.Slice(candidates, func(i, j int) bool {
		return compareGuidedCandidatesDesc(candidates[i], candidates[j])
	})

	found := make([]map[string]any, 0)
	seen := make(map[string]struct{}, len(nativeGuidedOperations)+3)
	for _, summary := range candidates {
		if summary.Op != "reads/convert" {
			if _, dup := seen[summary.Op]; dup {
				continue
			}
		}
		jobSnap, jerr := s.readJobSnapshotWithSnapshot(r.Context(), ws, summary.ID, true)
		if jerr != nil || jobSnap == nil || jobSnap.Status != "succeeded" || jobSnap.Result == nil {
			continue
		}
		dedupKey := summary.Op
		if summary.Op == "reads/convert" {
			to, _ := jobSnap.Params["to"].(string)
			switch to {
			case "cram", "bam", "fastq", "ubam":
				dedupKey = summary.Op + ":" + to
			default:
				continue
			}
			if _, dup := seen[dedupKey]; dup {
				continue
			}
		}
		if !isGuidedSourceMatch(r.Context(), jobSnap, sourceCheck.resolved, roots, exactAllowed) {
			continue
		}
		seen[dedupKey] = struct{}{}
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
		if len(seen) == len(nativeGuidedOperations)+3 {
			break
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"jobs": found})
}

func isTruthyParam(v any) bool {
	switch val := v.(type) {
	case nil:
		return false
	case bool:
		return val
	case string:
		return val != ""
	case float64:
		return val != 0
	case int:
		return val != 0
	case int64:
		return val != 0
	case []any:
		return len(val) > 0
	case map[string]any:
		return len(val) > 0
	default:
		return true
	}
}

func guidedSelectsSample(job *jobSnapshot) bool {
	if job == nil || job.Params == nil {
		return false
	}
	for _, key := range []string{"samples", "proband_sample", "mother_sample", "father_sample"} {
		if isTruthyParam(job.Params[key]) {
			return true
		}
	}
	if isTruthyParam(job.Params["sample"]) && !(job.Op == "reads/convert" && job.Params["to"] == "ubam") {
		return true
	}
	return false
}

func isGuidedVCFPath(p string) bool {
	lower := strings.ToLower(p)
	for _, suf := range []string{".vcf", ".vcf.gz", ".vcf.bgz", ".gvcf", ".gvcf.gz", ".gvcf.bgz", ".bcf"} {
		if strings.HasSuffix(lower, suf) {
			return true
		}
	}
	return false
}

func isGuidedFastqPath(p string) bool {
	lower := strings.ToLower(p)
	for _, suf := range []string{".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgz", ".fastq", ".fq"} {
		if strings.HasSuffix(lower, suf) {
			return true
		}
	}
	return false
}

func isGuidedFastqInspect(job *jobSnapshot) bool {
	if job.Op != "inspect" {
		return false
	}
	if p, _ := job.Params["input"].(string); isGuidedFastqPath(p) {
		return true
	}
	for _, rec := range job.Result.Inputs {
		if strings.EqualFold(rec.Role, "fastq") || strings.EqualFold(rec.Kind, "fastq") || isGuidedFastqPath(rec.Path) {
			return true
		}
	}
	return false
}

func isGuidedAlignmentPath(p string) bool {
	lower := strings.ToLower(p)
	return strings.HasSuffix(lower, ".bam") || strings.HasSuffix(lower, ".cram")
}

func isGuidedAlignmentKind(kind string) bool {
	lower := strings.ToLower(kind)
	return lower == "bam" || lower == "cram"
}

func alignmentHeaderSingleSampleComplete(headerText string) bool {
	rgCount := 0
	distinctSM := make(map[string]struct{})
	for _, line := range strings.Split(headerText, "\n") {
		line = strings.TrimRight(line, "\r")
		if !strings.HasPrefix(line, "@RG\t") {
			continue
		}
		rgCount++
		lastSM := ""
		for _, field := range strings.Split(line[4:], "\t") {
			tag, val, ok := strings.Cut(field, ":")
			if !ok || tag != "SM" {
				continue
			}
			lastSM = val
			if val != "" {
				distinctSM[val] = struct{}{}
			}
		}
		if strings.TrimSpace(lastSM) == "" {
			return false
		}
	}
	return rgCount > 0 && len(distinctSM) == 1
}

const guidedAlignmentHeaderLimit int64 = 2 << 20

func verifyGuidedSingleSampleAlignment(
	ctx context.Context,
	rec jobFileRecord,
	resolvedPath string,
	expectedID FileIdentity,
	roots []string,
	exactAllowed map[string]struct{},
) bool {
	kind := strings.ToLower(rec.Kind)
	if kind != "bam" && kind != "cram" {
		return false
	}
	if rec.Fingerprint == "" {
		return false
	}
	var samples []string
	if rec.Artifact != nil {
		samples = rec.Artifact.Samples
	}
	single := len(samples) == 1 && strings.TrimSpace(samples[0]) != ""
	if !((kind == "bam" && single) || (kind == "cram" && (single || len(samples) == 0))) {
		return false
	}

	openRoots := roots
	if len(roots) > 0 && len(exactAllowed) > 0 {
		inRoot := false
		for _, r := range roots {
			if pathInsideRoot(r, resolvedPath) {
				inRoot = true
				break
			}
		}
		if !inRoot {
			if _, ok := exactAllowed[library.PathKey(resolvedPath)]; ok {
				openRoots = []string{filepath.Dir(resolvedPath)}
			}
		}
	}
	f, openID, _, err := openConfinedRegularFile(ctx, resolvedPath, openRoots, true, nil)
	if err != nil {
		return false
	}
	defer f.Close()
	if !fileIdentityEqual(openID, expectedID) {
		return false
	}
	hdr, err := hts.SniffReader(f, guidedAlignmentHeaderLimit)
	if err != nil || hdr == nil {
		return false
	}
	if (kind == "bam" && hdr.Format != hts.FormatBAM) || (kind == "cram" && hdr.Format != hts.FormatCRAM) {
		return false
	}
	if !alignmentHeaderSingleSampleComplete(hdr.HeaderText) {
		return false
	}
	afterMeta, err := confined.FileHandleMeta(f)
	if err != nil || !fileIdentityEqual(metaToIdentity(afterMeta), openID) {
		return false
	}
	return true
}

func isGuidedSourceMatch(ctx context.Context, job *jobSnapshot, resolvedSource string, roots []string, exactAllowed map[string]struct{}) bool {
	if job.Params == nil || job.Result == nil {
		return false
	}
	var (
		hasMultisample bool
		multisample    bool
	)
	if job.Result.Metrics != nil {
		if ms, ok := job.Result.Metrics["vcf_multisample"].(bool); ok {
			hasMultisample = true
			multisample = ms
		}
	}
	_, isInspectionOp := nativeGuidedInspectionOps[job.Op]
	_, isCoverageOp := nativeGuidedCoverageOps[job.Op]
	isVcfDirectOp := job.Op == "inspect" || job.Op == "qc/vcf"
	if guidedSelectsSample(job) || (!isVcfDirectOp && hasMultisample && multisample) {
		return false
	}
	if job.Op == "qc/vcf" && isTruthyParam(job.Params["extra_vcf"]) {
		return false
	}
	if isCoverageOp {
		for _, key := range []string{
			"region", "regions", "chrom", "chromosome", "chromosomes",
			"contig", "contigs", "gene", "by", "bed", "targets",
			"wes", "bins", "status",
		} {
			if isTruthyParam(job.Params[key]) {
				return false
			}
		}
	}
	if job.Op == "reads/convert" && (job.Params["to"] == "cram" || job.Params["to"] == "bam") {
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
	if job.Op == "microarray/identify" {
		if !isTruthyParam(job.Params["detailed"]) {
			return false
		}
	}
	finishedTS, err := parseJobTimestamp(job.Finished, job.FinishedNs)
	if err != nil {
		finishedTS = parsedJobTimestamp{t: time.Now().UTC(), hasFraction: true}
	}
	if isGuidedFastqInspect(job) {
		p, _ := job.Params["input"].(string)
		if p == "" || len(job.Result.Inputs) == 0 {
			return false
		}
		paramChk := checkJobFileRecordWithExact(jobFileRecord{Path: p}, roots, exactAllowed, false)
		if paramChk.state != "available" || paramChk.onlineOnly {
			return false
		}
		// Match paths first before reading multi-MiB fingerprints so unrelated
		// FASTQ receipts never incur quadratic disk reads during library lookups.
		matchedSource := false
		matchedParam := false
		for _, rec := range job.Result.Inputs {
			chk := checkJobFileRecordWithExact(rec, roots, exactAllowed, true)
			if chk.state != "available" || chk.onlineOnly {
				return false
			}
			if sameCanonicalPath(chk.resolved, resolvedSource) {
				matchedSource = true
			}
			if sameCanonicalPath(chk.resolved, paramChk.resolved) {
				matchedParam = true
			}
		}
		if !matchedSource || !matchedParam {
			return false
		}
		for _, rec := range job.Result.Inputs {
			if !matchesWGSEFP1WithExact(ctx, rec, roots, exactAllowed, finishedTS, false) {
				return false
			}
		}
		return len(job.Result.Details) > 0 || len(job.Result.Metrics) > 0
	}
	inputFields := []string{"input"}
	if job.Op == "qc/vcf" {
		if v, _ := job.Params["vcf_input"].(string); v != "" {
			inputFields = []string{"vcf_input"}
		}
	}
	if job.Op == "qc/fastqc" {
		if inp, _ := job.Params["input"].(string); inp != "" {
			if r2, _ := job.Params["r2"].(string); r2 != "" {
				inputFields = []string{"input", "r2"}
			} else {
				inputFields = []string{"input"}
			}
		} else if r1, _ := job.Params["r1"].(string); r1 != "" {
			if r2, _ := job.Params["r2"].(string); r2 != "" {
				inputFields = []string{"r1", "r2"}
			} else {
				inputFields = []string{"r1"}
			}
		}
	}
	if job.Op == "reads/convert" && job.Params["to"] == "ubam" {
		if inp, _ := job.Params["input"].(string); inp == "" {
			if r2, _ := job.Params["r2"].(string); r2 != "" {
				inputFields = []string{"r1", "r2"}
			} else {
				inputFields = []string{"r1"}
			}
		}
	}
	matchedSource := false
	rawInputs := make([]string, 0, len(inputFields))
	resolvedInputs := make([]string, 0, len(inputFields))
	for _, field := range inputFields {
		p, _ := job.Params[field].(string)
		if p == "" {
			return false
		}
		rawInputs = append(rawInputs, p)
		chk := checkJobFileRecordWithExact(jobFileRecord{Path: p}, roots, exactAllowed, false)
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
	// Reject VCF/BCF inputs unless the job explicitly verified vcf_multisample == false,
	// except for direct VCF inspection/QC ops (inspect, qc/vcf) which inspect any VCF/gVCF/BCF file directly.
	if !isVcfDirectOp && !(hasMultisample && !multisample) {
		for _, p := range rawInputs {
			if isGuidedVCFPath(p) {
				return false
			}
		}
		for _, p := range resolvedInputs {
			if isGuidedVCFPath(p) {
				return false
			}
		}
	}
	_, isReportOp := nativeGuidedReportOps[job.Op]
	for _, inpPath := range resolvedInputs {
		matchedRec := false
		for _, rec := range job.Result.Inputs {
			chk := checkJobFileRecordWithExact(rec, roots, exactAllowed, true)
			if chk.state != "available" || chk.onlineOnly || !sameCanonicalPath(chk.resolved, inpPath) {
				continue
			}
			if !matchesWGSEFP1WithExact(ctx, rec, roots, exactAllowed, finishedTS, false) {
				continue
			}
			if (isReportOp || isCoverageOp) && (isGuidedAlignmentPath(inpPath) || isGuidedAlignmentKind(rec.Kind)) {
				if !verifyGuidedSingleSampleAlignment(ctx, rec, chk.resolved, chk.identity, roots, exactAllowed) {
					continue
				}
			}
			matchedRec = true
			break
		}
		if !matchedRec {
			return false
		}
	}
	if isInspectionOp && len(job.Result.Outputs) == 0 {
		return len(job.Result.Details) > 0 || len(job.Result.Metrics) > 0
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
		if !matchesWGSEFP1(ctx, outRec, roots, finishedTS, false) {
			return false
		}
		foundOutput = true
	}
	// Detailed microarray/identify with --no-html records structured metrics/details without
	// writing output files; accept once input verification passed (while still
	// verifying every output above whenever outputs were recorded).
	if !foundOutput && len(job.Result.Outputs) == 0 {
		if job.Op == "microarray/identify" {
			return true
		}
	}
	return foundOutput
}
