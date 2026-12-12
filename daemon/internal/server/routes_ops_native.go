package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

var automaticOriginOps = map[string]struct{}{
	"ref/status":          {},
	"ref/library-list":    {},
	"example-genome/list": {},
	"deps/list":           {},
}

var allowedOriginSurfaces = map[string]struct{}{
	"tools":      {},
	"person":     {},
	"library":    {},
	"guided":     {},
	"references": {},
	"batch":      {},
}

func (s *Server) effectiveNativeAllowedRoots(ws workspaceSnapshot) []string {
	switch {
	case ws.nativeLibrary != nil:
		roots := ws.nativeLibrary.AllowedRoots()
		if roots == nil {
			return []string{}
		}
		return roots
	case ws.nativeJobs != nil && ws.nativeJobs.HasDynamicAllowed():
		roots := ws.nativeJobs.Allowed()
		if roots == nil {
			return []string{}
		}
		return roots
	case s.cfg.PreflightAllowed != nil:
		cp := make([]string, len(s.cfg.PreflightAllowed))
		copy(cp, s.cfg.PreflightAllowed)
		return cp
	case ws.nativeJobs != nil:
		return ws.nativeJobs.Allowed()
	default:
		return nil
	}
}

func (s *Server) buildPreflightContext(mgr *jobs.Manager, local bool) jobs.PreflightContext {
	ws := s.snapshotWorkspace()
	ws.nativeJobs = mgr
	return s.buildPreflightContextForWorkspace(ws, local)
}

func (s *Server) buildPreflightContextForWorkspace(ws workspaceSnapshot, local bool) jobs.PreflightContext {
	var pctx jobs.PreflightContext
	if ws.nativeJobs != nil {
		pctx = ws.nativeJobs.PreflightContext(s.cfg.AllowDestructive, false)
	}
	pctx.Allowed = s.effectiveNativeAllowedRoots(ws)
	if pctx.ConfigPath == "" {
		pctx.ConfigPath = s.activeConfigFilePath()
	}
	pctx.Local = local
	if s.cfg.EffectiveNetworkMode != nil {
		mode := strings.ToLower(strings.TrimSpace(s.cfg.EffectiveNetworkMode()))
		if mode == "off" || mode == "low" || mode == "full" {
			pctx.Network = mode
		}
	}
	if pctx.Network == "" {
		pctx.Network = s.effectiveNetworkMode()
	}
	return pctx
}

// handleNativeV1Ops serves native Phase 2 operation catalog, resource estimation, and
// operation submission endpoints directly through PreflightEvaluator + NativeJobManager:
//   - GET  /v1/ops
//   - GET  /v1/operations
//   - GET  /v1/ops/{op}
//   - POST /v1/estimate
//   - POST /v1/ops/{op} (including /v1/ops/{group}/{action})
//
// Returns false when native preflight / jobs are not configured so Phase 1 upstream proxying stays intact.
func (s *Server) handleNativeV1Ops(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	ws := s.snapshotWorkspace()
	mgr := ws.nativeJobs
	preflight := s.preflight
	if mgr == nil || preflight == nil {
		return false
	}

	// Enforce strict desktop loopback gating defensively.
	localDesktop := auth.IsLocalDesktopRequest(r, info.listenPort) && info.desktopAuthenticated
	if !localDesktop {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusForbidden,
			Code:    "bad_host",
			Message: "The desktop job bridge is only available on loopback.",
		}, true)
		return true
	}

	pathname := r.URL.Path
	method := r.Method

	switch {
	case (pathname == "/v1/ops" || pathname == "/v1/operations") && method == http.MethodGet:
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
			return true
		}
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		ops, err := preflight.ListOperations(r.Context(), pctx)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		summaries := make([]jobs.OperationSummary, 0, len(ops))
		for _, op := range ops {
			summaries = append(summaries, op.ToSummary())
		}
		writeJSON(w, http.StatusOK, map[string]any{"ops": summaries})
		return true

	case pathname == "/v1/system" && method == http.MethodGet:
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
			return true
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "This route does not accept query parameters."}, true)
			return true
		}
		qe, ok := preflight.(jobs.ServerQueryEvaluator)
		if !ok {
			return false
		}
		s.capabilitiesMu.Lock()
		cached := s.cachedCapabilities
		s.capabilitiesMu.Unlock()
		if cached != nil {
			writeJSON(w, http.StatusOK, cached)
			return true
		}
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		caps, err := qe.Capabilities(r.Context(), pctx)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		s.capabilitiesMu.Lock()
		s.cachedCapabilities = caps
		s.capabilitiesMu.Unlock()
		writeJSON(w, http.StatusOK, caps)
		return true

	case pathname == "/v1/working-copies" && method == http.MethodGet:
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
			return true
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Working copies do not accept query parameters."}, true)
			return true
		}
		qe, ok := preflight.(jobs.ServerQueryEvaluator)
		if !ok {
			return false
		}
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		res, err := qe.ListWorkingCopies(r.Context(), pctx)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		writeJSON(w, http.StatusOK, res)
		return true

	case v1WorkingCopyRe.MatchString(pathname) && method == http.MethodDelete:
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
			return true
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Working copies do not accept query parameters."}, true)
			return true
		}
		qe, ok := preflight.(jobs.ServerQueryEvaluator)
		if !ok {
			return false
		}
		key := strings.TrimPrefix(pathname, "/v1/working-copies/")
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		res, err := qe.RemoveWorkingCopy(r.Context(), key, pctx)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		writeJSON(w, http.StatusOK, res)
		return true

	case pathname == "/v1/estimate" && method == http.MethodPost:
		s.handleNativeV1Estimate(w, r, ws, preflight)
		return true

	case v1OperationRe.MatchString(pathname) && method == http.MethodGet:
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
			return true
		}
		opName := strings.TrimPrefix(pathname, "/v1/ops/")
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		desc, err := preflight.DescribeOperation(r.Context(), opName, pctx)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		writeJSON(w, http.StatusOK, desc)
		return true

	case v1OperationRe.MatchString(pathname) && method == http.MethodPost:
		s.handleNativeV1RunOp(w, r, ws, mgr, preflight)
		return true

	default:
		return false
	}
}

func (s *Server) handleNativeV1Estimate(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	preflight jobs.PreflightEvaluator,
) {
	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	if len(body) != 2 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Expected an object with 'op' and 'params'."}, true)
		return
	}
	opName, okOp := body["op"].(string)
	rawParams, hasParams := body["params"]
	if !okOp || !hasParams || opName == "" || opName != strings.Trim(opName, "/") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "'op' must be an operation ID."}, true)
		return
	}
	paramsObj, okParams := rawParams.(map[string]any)
	if !okParams || paramsObj == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "'params' must be a JSON object."}, true)
		return
	}

	offlineBody := applyOfflineParameters("/v1/estimate", body)
	offlineParams, _ := offlineBody["params"].(map[string]any)

	q := r.URL.Query()
	checkDeps := true
	if q.Has("check_dependencies") {
		checkDeps = queryFlag(r, "check_dependencies")
	}
	callerChecks := q.Get("caller_checks") == "1"

	pctx := s.buildPreflightContextForWorkspace(ws, true)
	est, err := preflight.Estimate(r.Context(), jobs.EstimateRequest{
		Op:                opName,
		Params:            offlineParams,
		CheckDependencies: checkDeps,
		CallerChecks:      callerChecks,
		Context:           pctx,
	})
	if err != nil {
		writeJobsError(w, err, true)
		return
	}
	writeJSON(w, http.StatusOK, est)
}

func (s *Server) handleNativeV1RunOp(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	mgr *jobs.Manager,
	preflight jobs.PreflightEvaluator,
) {
	if len(r.Header.Values("X-WGSE-Job-ID")) > 1 || len(r.Header.Values("X-WGSE-Origin")) > 1 {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "bad_headers",
			Message: "Duplicate request headers are refused.",
		}, true)
		return
	}

	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}

	var jobID string
	if vals := r.Header.Values("X-WGSE-Job-ID"); len(vals) == 1 {
		if err := jobs.RequireUUIDv4(vals[0]); err != nil {
			writeJobsError(w, err, true)
			return
		}
		jobID = vals[0]
	}

	waitDur, herr := parseWaitSeconds(r)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}

	params, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}
	params = applyOfflineParameters(r.URL.Path, params)

	opName := strings.TrimPrefix(r.URL.Path, "/v1/ops/")

	var card *bool
	if r.URL.Query().Has("card") {
		v := queryFlag(r, "card")
		card = &v
	}

	origin, err := parseSubmittedOrigin(r.Header.Get("X-WGSE-Origin"), true, opName)
	if err != nil {
		writeJobsError(w, err, true)
		return
	}

	allowOnlineOnly := queryFlag(r, "allow_online_only")
	onlineOnlyDigest := r.URL.Query().Get("online_only_digest")

	// Serialize job admission per workspace generation, matching routes_proxy.go.
	select {
	case ws.admissionGate <- struct{}{}:
	case <-r.Context().Done():
		return
	}
	gateHeld := true
	releaseGate := func() {
		if gateHeld {
			<-ws.admissionGate
			gateHeld = false
		}
	}
	defer releaseGate()

	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, true)
		return
	}

	wsLease, leaseErr := mgr.HoldWorkspace()
	if leaseErr != nil {
		writeJobsError(w, leaseErr, true)
		return
	}
	leaseTransferred := false
	defer func() {
		if !leaseTransferred && wsLease != nil {
			wsLease.Release()
		}
	}()

	pctx := s.buildPreflightContextForWorkspace(ws, true)
	sub, err := preflight.PrepareSubmission(r.Context(), jobs.PrepareRequest{
		Op:               opName,
		Params:           params,
		AllowOnlineOnly:  allowOnlineOnly,
		OnlineOnlyDigest: onlineOnlyDigest,
		Context:          pctx,
	})
	if err != nil {
		writeJobsError(w, err, true)
		return
	}
	if sub.Op == "" {
		sub.Op = opName
	}
	if sub.Kind == "" {
		sub.Kind = jobs.KindJob
	}

	approvedOnlineOnly, err := jobs.ValidateSubmissionAdmission(sub, pctx, allowOnlineOnly, onlineOnlyDigest)
	if err != nil {
		writeJobsError(w, err, true)
		return
	}

	leaseTransferred = true
	snap, err := mgr.Submit(jobs.SubmitRequest{
		ID:                   jobID,
		Op:                   sub.Op,
		Kind:                 sub.Kind,
		Params:               sub.Params,
		WriteFolders:         sub.WriteFolders,
		Card:                 card,
		ApprovedDownloadPlan: sub.ApprovedDownloadPlan,
		ApprovedOnlineOnly:   approvedOnlineOnly,
		ConversionEvidence:   sub.ConversionEvidence,
		Origin:               origin,
		HeldWorkspaceLease:   wsLease,
	})
	if err != nil {
		writeJobsError(w, err, true)
		return
	}

	// Release admission gate before optionally waiting on ?wait= so concurrent submissions are not blocked.
	releaseGate()

	if waitDur > 0 && !snap.Done() {
		waitCtx, cancel := s.sseContext(r, ws)
		defer cancel()
		waited, werr := mgr.Wait(waitCtx, snap.ID(), waitDur)
		if werr != nil {
			if errors.Is(werr, context.Canceled) {
				return
			}
			writeJobsError(w, werr, true)
			return
		}
		if waited != nil {
			snap = waited
		}
	}

	status := http.StatusAccepted
	if snap.Done() {
		status = http.StatusOK
	}
	writeJSON(w, status, snap.View(jobs.ViewOptions{
		Full: queryFlag(r, "full"),
	}))
}

func (s *Server) readBoundedJSONBody(r *http.Request) ([]byte, *auth.HTTPError) {
	if r.ContentLength > s.cfg.MaxBodyBytes {
		return nil, &auth.HTTPError{
			Status:  http.StatusRequestEntityTooLarge,
			Code:    "too_large",
			Message: "Request body is too large.",
		}
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
	if err != nil {
		return nil, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "bad_request",
			Message: "Could not read request body.",
		}
	}
	if int64(len(raw)) > s.cfg.MaxBodyBytes {
		return nil, &auth.HTTPError{
			Status:  http.StatusRequestEntityTooLarge,
			Code:    "too_large",
			Message: "Request body is too large.",
		}
	}
	return raw, nil
}

// parseSubmittedOrigin ports submitted_origin() from src/wgsextract_cli/server/job_origin.py.
func parseSubmittedOrigin(header string, local bool, op string) (*jobs.JobOrigin, error) {
	if !local {
		return nil, nil
	}
	if _, auto := automaticOriginOps[op]; auto {
		return &jobs.JobOrigin{Surface: "automatic"}, nil
	}
	if header == "" {
		return &jobs.JobOrigin{Surface: "api"}, nil
	}
	const errMsg = "Job origin must name a supported surface."
	if len(header) > 2048 {
		return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
	}
	decoded, err := url.PathUnescape(header)
	if err != nil || !utf8.ValidString(decoded) {
		return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
	}
	var obj map[string]any
	if err := json.Unmarshal([]byte(decoded), &obj); err != nil || obj == nil {
		return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
	}
	for k := range obj {
		if k != "surface" && k != "people" {
			return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
		}
	}
	surface, ok := obj["surface"].(string)
	if !ok {
		return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
	}
	if _, valid := allowedOriginSurfaces[surface]; !valid {
		return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
	}

	origin := &jobs.JobOrigin{Surface: surface}
	if rawPeople, exists := obj["people"]; exists {
		list, ok := rawPeople.([]any)
		if !ok {
			return nil, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: errMsg}
		}
		seen := make(map[string]struct{}, 4)
		var names []string
		for _, item := range list {
			s, ok := item.(string)
			if !ok || !isDisplayableOriginName(s) {
				continue
			}
			trimmed := strings.TrimSpace(s)
			if _, dup := seen[trimmed]; dup {
				continue
			}
			seen[trimmed] = struct{}{}
			names = append(names, trimmed)
			if len(names) >= 4 {
				break
			}
		}
		if len(names) > 0 {
			origin.People = names
		}
	}
	return origin, nil
}

func isDisplayableOriginName(person string) bool {
	if person == "" || strings.TrimSpace(person) == "" {
		return false
	}
	if utf8.RuneCountInString(person) > 96 {
		return false
	}
	for _, r := range person {
		if isUnsafeOriginRune(r) {
			return false
		}
	}
	return true
}

func isUnsafeOriginRune(r rune) bool {
	switch r {
	case '\u061c', '\u200e', '\u200f',
		'\u202a', '\u202b', '\u202c', '\u202d', '\u202e',
		'\u2066', '\u2067', '\u2068', '\u2069':
		return true
	}
	return unicode.Is(unicode.Cc, r) ||
		unicode.Is(unicode.Cs, r) ||
		unicode.Is(unicode.Co, r) ||
		unicode.Is(unicode.Zl, r) ||
		unicode.Is(unicode.Zp, r)
}
