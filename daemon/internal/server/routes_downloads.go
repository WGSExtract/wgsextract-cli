package server

import (
	"context"
	"net/http"
	"regexp"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

var (
	publicDownloadOpRe   = regexp.MustCompile(`^[a-z0-9-]+(?:/[a-z0-9-]+)*$`)
	publicDownloadIDRe   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$`)
	publicDownloadPlanRe = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

func isAllASCIIDigitsString(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func publicDownloadUsageErr() *auth.HTTPError {
	return &auth.HTTPError{
		Status:  http.StatusBadRequest,
		Code:    "usage",
		Message: "Select a catalog reference, public resource or example.",
	}
}

func networkModeRank(mode string) int {
	switch mode {
	case "full":
		return 0
	case "low":
		return 1
	case "off":
		return 2
	default:
		return -1
	}
}

func moreRestrictiveNetworkMode(listenerMode, requestedMode string) string {
	lr := networkModeRank(listenerMode)
	rr := networkModeRank(requestedMode)
	if lr < 0 {
		return requestedMode
	}
	if rr < 0 {
		return listenerMode
	}
	if lr >= rr {
		return listenerMode
	}
	return requestedMode
}

func (s *Server) listenerDownloadNetworkPolicy() string {
	if s.cfg.EffectiveNetworkMode != nil {
		mode := strings.ToLower(strings.TrimSpace(s.cfg.EffectiveNetworkMode()))
		if mode == "off" || mode == "low" || mode == "full" {
			return mode
		}
	}
	if s.cfg.CLIOnly {
		return ""
	}
	return s.effectiveNetworkMode()
}

// handleNativeV1Downloads serves POST /v1/downloads natively in Go, matching
// src/wgsextract_cli/server/public_downloads.py.
func (s *Server) handleNativeV1Downloads(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	mgr *jobs.Manager,
	preflight jobs.PreflightEvaluator,
) {
	if r.URL.RawQuery != "" {
		writeHTTPError(w, publicDownloadUsageErr(), true)
		return
	}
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
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}

	// Validate top-level key shape: {kind, id} (+ optional options) for review,
	// or {kind, id, plan, network, allow_large_download} (+ optional options) for launch.
	_, hasPlan := body["plan"]
	review := !hasPlan
	allowedKeys := map[string]struct{}{
		"kind":    {},
		"id":      {},
		"options": {},
	}
	requiredKeys := []string{"kind", "id"}
	if !review {
		allowedKeys["plan"] = struct{}{}
		allowedKeys["network"] = struct{}{}
		allowedKeys["allow_large_download"] = struct{}{}
		requiredKeys = append(requiredKeys, "plan", "network", "allow_large_download")
	}
	for k := range body {
		if _, ok := allowedKeys[k]; !ok {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
	}
	for _, rk := range requiredKeys {
		if _, ok := body[rk]; !ok {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
	}

	kind, okKind := body["kind"].(string)
	identifier, okID := body["id"].(string)
	if !okKind || !okID {
		writeHTTPError(w, publicDownloadUsageErr(), true)
		return
	}
	if kind == "analysis" {
		if !publicDownloadOpRe.MatchString(identifier) {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
	} else {
		switch kind {
		case "reference", "example", "example-tag", "example-all", "resource":
		default:
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
		if !publicDownloadIDRe.MatchString(identifier) || isAllASCIIDigitsString(identifier) {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
	}
	if rawOpts, hasOpts := body["options"]; hasOpts {
		if optsMap, ok := rawOpts.(map[string]any); !ok || optsMap == nil {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
	}

	var (
		jobID              string
		requestedMode      string
		allowLargeDownload bool
		origin             *jobs.JobOrigin
	)
	if kind == "analysis" {
		var oerr error
		origin, oerr = parseSubmittedOrigin(r.Header.Get("X-WGSE-Origin"), true, identifier)
		if oerr != nil {
			writeJobsError(w, oerr, true)
			return
		}
	}

	listenerPolicy := s.listenerDownloadNetworkPolicy()
	if !review {
		planStr, okPlan := body["plan"].(string)
		modeStr, okMode := body["network"].(string)
		allowLarge, okLarge := body["allow_large_download"].(bool)
		vals := r.Header.Values("X-WGSE-Job-ID")
		if !okPlan || !publicDownloadPlanRe.MatchString(planStr) ||
			!okMode || (modeStr != "low" && modeStr != "full") ||
			!okLarge || len(vals) != 1 || vals[0] == "" {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
		if err := jobs.RequireUUIDv4(vals[0]); err != nil {
			writeJobsError(w, err, true)
			return
		}
		jobID = vals[0]
		requestedMode = modeStr
		allowLargeDownload = allowLarge
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	if review {
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		pctx.Network = "off"
		pctx.AllowLargeDownload = false
		res, supported, err := jobs.PreparePublicDownload(callCtx, preflight, body, pctx)
		if !supported {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusServiceUnavailable,
				Code:    "upstream_unavailable",
				Message: "Public download review is unavailable.",
			}, true)
			return
		}
		if err != nil {
			if r.Context().Err() != nil {
				return
			}
			writeJobsError(w, err, true)
			return
		}
		writeJSON(w, http.StatusOK, res.Plan)
		return
	}

	// Serialize consented download launch through the workspace admission gate.
	select {
	case ws.admissionGate <- struct{}{}:
	case <-r.Context().Done():
		return
	}
	defer func() { <-ws.admissionGate }()

	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, true)
		return
	}

	if err := mgr.CheckJobIDAvailable(jobID); err != nil {
		writeJobsError(w, err, true)
		return
	}

	effective := moreRestrictiveNetworkMode(listenerPolicy, requestedMode)
	if effective == "off" || (effective == "low" && !allowLargeDownload) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusForbidden,
			Code:    "download_network_blocked",
			Message: "Network policy blocks this download.",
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
	pctx.Network = listenerPolicy
	pctx.AllowLargeDownload = allowLargeDownload

	res, supported, err := jobs.PreparePublicDownload(callCtx, preflight, body, pctx)
	if !supported {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Code:    "upstream_unavailable",
			Message: "Public download launch is unavailable.",
		}, true)
		return
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, true)
		return
	}
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeJobsError(w, err, true)
		return
	}
	if res.Submission == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Code:    "internal",
			Message: "Preflight returned an empty submission.",
		}, true)
		return
	}

	// Consent for public downloads never approves online-only inputs.
	if _, err := jobs.ValidateSubmissionAdmission(res.Submission, pctx, false, ""); err != nil {
		writeJobsError(w, err, true)
		return
	}

	subKind := res.Submission.Kind
	if subKind == "" {
		subKind = jobs.KindJob
	}
	leaseTransferred = true
	snap, err := mgr.Submit(jobs.SubmitRequest{
		ID:                   jobID,
		Op:                   res.Submission.Op,
		Kind:                 subKind,
		Params:               res.Submission.Params,
		WriteFolders:         res.Submission.WriteFolders,
		ApprovedDownloadPlan: res.Submission.ApprovedDownloadPlan,
		Origin:               origin,
		HeldWorkspaceLease:   wsLease,
	})
	if err != nil {
		writeJobsError(w, err, true)
		return
	}

	writeJSON(w, http.StatusAccepted, snap.View(jobs.ViewOptions{}))
}
