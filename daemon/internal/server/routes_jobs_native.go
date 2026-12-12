package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

const maxJobWaitSeconds = 600.0

var (
	v1JobCancelRe    = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/cancel$`)
	v1JobIDRe        = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)$`)
	v1JobEventsIDRe  = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/events$`)
	v1JobLogIDRe     = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/log$`)
	v1JobHistoryIDRe = regexp.MustCompile(`^/v1/job-history/([A-Za-z0-9-]+)$`)
)

func (s *Server) sseOptions() jobs.SSEOptions {
	return jobs.SSEOptions{
		Keepalive:    s.cfg.SSEKeepalive,
		WriteTimeout: s.cfg.SSEWriteTimeout,
	}
}

func (s *Server) sseContext(r *http.Request) (context.Context, context.CancelFunc) {
	// Derive from r.Context() (which carries client disconnect + remote session revocation)
	// and link s.serverCtx so graceful server shutdown closes open SSE streams immediately.
	// Never acquires s.workspaceMu (#2648).
	ctx, cancel := context.WithCancel(r.Context())
	stop := context.AfterFunc(s.serverCtx, cancel)
	return ctx, func() {
		stop()
		cancel()
	}
}

func writeJobsError(w http.ResponseWriter, err error, jobServerReq bool) {
	var reqErr *jobs.RequestError
	if errors.As(err, &reqErr) && reqErr != nil {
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

// handleNativeV1Jobs serves /v1/jobs* and /v1/job-history* directly from the native Go
// JobManager when configured. Returns true if the route was handled.
func (s *Server) handleNativeV1Jobs(w http.ResponseWriter, r *http.Request, _ requestAuthInfo) bool {
	mgr := s.cfg.NativeJobManager
	if mgr == nil {
		return false
	}
	pathname := r.URL.Path
	method := r.Method

	// Global job SSE stream: MUST be checked before v1JobIDRe since "events" matches [A-Za-z0-9-]+.
	if pathname == "/v1/jobs/events" {
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
			return true
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		sseCtx, cancel := s.sseContext(r)
		defer cancel()
		sub := mgr.SubscribeGlobal(true)
		_ = jobs.WriteGlobalSSE(sseCtx, w, sub, s.sseOptions())
		return true
	}

	if pathname == "/v1/jobs" {
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
			return true
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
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
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
			return true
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
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
			return true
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
		sseCtx, cancel := s.sseContext(r)
		defer cancel()
		_ = jobs.WriteJobSSE(sseCtx, w, sub, s.sseOptions())
		return true
	}

	if m := v1JobLogIDRe.FindStringSubmatch(pathname); m != nil {
		if method != http.MethodGet && method != http.MethodHead {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
			return true
		}
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
			return true
		}
		s.serveNativeJobLog(w, r, m[1], true)
		return true
	}

	if m := v1JobIDRe.FindStringSubmatch(pathname); m != nil {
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
				snap, err = mgr.Wait(r.Context(), m[1], waitDur)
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
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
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

// handleNativeNextJobs serves /api/next/jobs* directly from the native Go JobManager when
// configured, enforcing desktop vs redacted remote serialization and session-revocation SSE cleanup.
func (s *Server) handleNativeNextJobs(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	mgr := s.cfg.NativeJobManager
	if mgr == nil {
		return false
	}
	pathname := r.URL.Path
	method := r.Method
	local := info.desktopAuthenticated && auth.IsLocalDesktopRequest(r, info.listenPort)

	if pathname == "/api/next/jobs" {
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return true
		}
		status := r.URL.Query().Get("status")
		writeJSON(w, http.StatusOK, map[string]any{
			"jobs": mgr.Details(status, local),
		})
		return true
	}

	// Global SSE stream: check BEFORE nextJobActionRe since "events" matches [A-Za-z0-9-]+.
	if pathname == "/api/next/jobs/events" {
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return true
		}
		sseCtx, cancel := s.sseContext(r)
		defer cancel()
		sub := mgr.SubscribeGlobal(true)
		_ = jobs.WriteGlobalSSE(sseCtx, w, sub, s.sseOptions())
		return true
	}

	am := nextJobActionRe.FindStringSubmatch(pathname)
	if am == nil {
		return false
	}
	jobID, action := am[1], am[2]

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
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return true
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
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return true
		}
		sub, err := mgr.SubscribeJob(jobID, parseLastEventID(r))
		if err != nil {
			writeJobsError(w, err, false)
			return true
		}
		sseCtx, cancel := s.sseContext(r)
		defer cancel()
		_ = jobs.WriteJobSSE(sseCtx, w, sub, s.sseOptions())
		return true

	case "log":
		if method != http.MethodGet {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
			return true
		}
		if !local {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Job logs are only available on this computer.", Code: "desktop_only"}, false)
			return true
		}
		s.serveNativeJobLog(w, r, jobID, false)
		return true

	default:
		// coverage, report, variants still fall through to existing handlers/proxy.
		return false
	}
}

func (s *Server) serveNativeJobLog(w http.ResponseWriter, r *http.Request, jobID string, jobServerReq bool) {
	mgr := s.cfg.NativeJobManager
	tail := 200
	if rawTail := r.URL.Query().Get("tail"); rawTail != "" {
		v, err := strconv.Atoi(rawTail)
		if err != nil || v < 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "tail and max_bytes must be nonnegative integers."}, jobServerReq)
			return
		}
		tail = v
	}
	var maxBytes int64
	if rawMax := r.URL.Query().Get("max_bytes"); rawMax != "" {
		v, err := strconv.ParseInt(rawMax, 10, 64)
		if err != nil || v < 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "tail and max_bytes must be nonnegative integers."}, jobServerReq)
			return
		}
		maxBytes = v
	}
	data, truncated, err := mgr.ReadLog(jobID, tail, maxBytes)
	if err != nil {
		writeJobsError(w, err, jobServerReq)
		return
	}
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	if truncated {
		w.Header().Set("X-WGSE-Log-Truncated", "1")
	} else {
		w.Header().Set("X-WGSE-Log-Truncated", "0")
	}
	w.WriteHeader(http.StatusOK)
	if r.Method != http.MethodHead && len(data) > 0 {
		_, _ = w.Write(data)
	}
}
