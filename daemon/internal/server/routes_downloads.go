package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

const (
	downloadApprovalLifetime = 5 * time.Minute
	maxDownloadApprovals     = 64
)

var (
	publicDownloadOpRe   = regexp.MustCompile(`^[a-z0-9-]+(?:/[a-z0-9-]+)*$`)
	publicDownloadIDRe   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$`)
	publicDownloadPlanRe = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

type downloadApproval struct {
	generation uint64
	kind       string
	id         string
	plan       string
	mode       string
	expires    time.Time
}

type downloadApprovalStore struct {
	mu    sync.Mutex
	order []string
	items map[string]downloadApproval
	now   func() time.Time
}

func newDownloadApprovalStore(nowFn func() time.Time) *downloadApprovalStore {
	if nowFn == nil {
		nowFn = time.Now
	}
	return &downloadApprovalStore{
		items: make(map[string]downloadApproval),
		now:   nowFn,
	}
}

func (st *downloadApprovalStore) take(ticket string) (downloadApproval, bool) {
	if ticket == "" {
		return downloadApproval{}, false
	}
	st.mu.Lock()
	defer st.mu.Unlock()
	app, ok := st.items[ticket]
	if !ok {
		return downloadApproval{}, false
	}
	delete(st.items, ticket)
	for i, k := range st.order {
		if k == ticket {
			st.order = append(st.order[:i], st.order[i+1:]...)
			break
		}
	}
	return app, true
}

func (st *downloadApprovalStore) put(app downloadApproval) (string, error) {
	var raw [16]byte
	if _, err := rand.Read(raw[:]); err != nil {
		return "", err
	}
	raw[6] = (raw[6] & 0x0f) | 0x40
	raw[8] = (raw[8] & 0x3f) | 0x80
	ticket := fmt.Sprintf("%s-%s-%s-%s-%s",
		hex.EncodeToString(raw[0:4]),
		hex.EncodeToString(raw[4:6]),
		hex.EncodeToString(raw[6:8]),
		hex.EncodeToString(raw[8:10]),
		hex.EncodeToString(raw[10:16]),
	)

	st.mu.Lock()
	defer st.mu.Unlock()
	for len(st.order) >= maxDownloadApprovals {
		oldest := st.order[0]
		st.order = st.order[1:]
		delete(st.items, oldest)
	}
	st.items[ticket] = app
	st.order = append(st.order, ticket)
	return ticket, nil
}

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

// handleNativeV1Downloads serves POST /v1/{data,ref}/downloads natively in Go for CLI-only listeners and enforces
// short-lived, single-use desktop approvals serialized with current network settings
// (matching routes_rerun.go) on the authenticated desktop bridge.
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
	// or {kind, id, plan, network, allow_large_download} (+ optional options, and
	// optional desktop-only approval) for launch.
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
		if !s.cfg.CLIOnly {
			allowedKeys["approval"] = struct{}{}
		}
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
	switch kind {
	case "analysis", "reference", "example", "example-tag", "example-all", "resource":
	default:
		writeHTTPError(w, publicDownloadUsageErr(), true)
		return
	}
	if (kind == "reference") != (r.URL.Path == "/v1/ref/downloads") {
		endpoint, code := "/v1/data/downloads", "use_data_downloads"
		if kind == "reference" {
			endpoint, code = "/v1/ref/downloads", "use_ref_downloads"
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: code, Message: "Use POST " + endpoint + " for this download kind."}, true)
		return
	}
	if kind == "analysis" {
		if !publicDownloadOpRe.MatchString(identifier) {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
	} else {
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
		planStr            string
		requestedMode      string
		allowLargeDownload bool
		origin             *jobs.JobOrigin
		foundApproved      bool
		approved           downloadApproval
	)
	if kind == "analysis" {
		var oerr error
		origin, oerr = parseSubmittedOrigin(r.Header.Get("X-WGSE-Origin"), true, identifier, nil)
		if oerr != nil {
			writeJobsError(w, oerr, true)
			return
		}
	}

	helperBody := body
	if !review {
		var okPlan, okMode, okLarge bool
		planStr, okPlan = body["plan"].(string)
		requestedMode, okMode = body["network"].(string)
		allowLargeDownload, okLarge = body["allow_large_download"].(bool)
		vals := r.Header.Values("X-WGSE-Job-ID")
		if !okPlan || !publicDownloadPlanRe.MatchString(planStr) ||
			!okMode || (requestedMode != "low" && requestedMode != "full") ||
			!okLarge || len(vals) != 1 || vals[0] == "" {
			writeHTTPError(w, publicDownloadUsageErr(), true)
			return
		}
		if err := jobs.RequireUUIDv4(vals[0]); err != nil {
			writeJobsError(w, err, true)
			return
		}
		jobID = vals[0]

		if !s.cfg.CLIOnly {
			approvalToken := jobID
			if rawApproval, hasApproval := body["approval"]; hasApproval {
				a, ok := rawApproval.(string)
				if !ok || strings.TrimSpace(a) == "" {
					writeHTTPError(w, publicDownloadUsageErr(), true)
					return
				}
				approvalToken = a
				helperBody = make(map[string]any, len(body)-1)
				for k, v := range body {
					if k != "approval" {
						helperBody[k] = v
					}
				}
			}
			approved, foundApproved = s.downloadApprovals.take(approvalToken)
		}
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	if review {
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		pctx.Network = "off"
		pctx.AllowLargeDownload = false
		res, supported, err := jobs.PreparePublicDownload(callCtx, preflight, helperBody, "", pctx)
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
		if s.cfg.CLIOnly {
			writeJSON(w, http.StatusOK, res.Plan)
			return
		}
		if err := s.withCurrentNetworkMode(func(mode string) error {
			if callCtx.Err() != nil {
				return callCtx.Err()
			}
			if !s.isCurrentWorkspace(ws.generation) {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusConflict,
					Code:    "workspace_changed",
					Message: "The job server changed. Refresh and try again.",
				}, true)
				return nil
			}
			if mode == "off" {
				writeJSON(w, http.StatusOK, desktopDownloadReview(res.Plan, "blocked", ""))
				return nil
			}
			ticket, terr := s.downloadApprovals.put(downloadApproval{
				generation: ws.generation,
				kind:       kind,
				id:         identifier,
				plan:       res.Plan.Plan,
				mode:       mode,
				expires:    s.downloadApprovals.now().Add(downloadApprovalLifetime),
			})
			if terr != nil {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusInternalServerError,
					Code:    "internal",
					Message: "Could not issue download approval.",
				}, true)
				return nil
			}
			writeJSON(w, http.StatusOK, desktopDownloadReview(res.Plan, mode, ticket))
			return nil
		}); err != nil && callCtx.Err() == nil {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusServiceUnavailable,
				Code:    "upstream_unavailable",
				Message: "Could not verify current network settings.",
			}, true)
		}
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

	dispatchLaunch := func(currentPolicy string, requireDesktopApproval bool) {
		if callCtx.Err() != nil {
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

		effective := moreRestrictiveNetworkMode(currentPolicy, requestedMode)
		if effective == "off" || (effective == "low" && !allowLargeDownload) {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusForbidden,
				Code:    "download_network_blocked",
				Message: "Network policy blocks this download.",
			}, true)
			return
		}

		if requireDesktopApproval {
			if !foundApproved ||
				approved.generation != ws.generation ||
				approved.kind != kind ||
				approved.id != identifier ||
				approved.plan != planStr ||
				approved.mode != currentPolicy ||
				!approved.expires.After(s.downloadApprovals.now()) {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusConflict,
					Code:    "download_plan_changed",
					Message: "Review the download again.",
				}, true)
				return
			}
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
		pctx.Network = currentPolicy
		pctx.AllowLargeDownload = allowLargeDownload

		res, supported, err := jobs.PreparePublicDownload(callCtx, preflight, helperBody, jobID, pctx)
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

		// Re-check CLI listener policy right before submission in case it tightened during preflight.
		if !requireDesktopApproval {
			freshPolicy := s.listenerDownloadNetworkPolicy()
			freshEff := moreRestrictiveNetworkMode(freshPolicy, requestedMode)
			if freshEff == "off" || (freshEff == "low" && !allowLargeDownload) {
				writeHTTPError(w, &auth.HTTPError{
					Status:  http.StatusForbidden,
					Code:    "download_network_blocked",
					Message: "Network policy blocks this download.",
				}, true)
				return
			}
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
			IsolatedOutdir:       res.Submission.IsolatedOutdir,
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

	if s.cfg.CLIOnly {
		dispatchLaunch(s.listenerDownloadNetworkPolicy(), false)
		return
	}

	// Desktop bridge: serialize final network-mode check, single-use approval verification,
	// preflight preparation, and job admission with app-settings writes (matching routes_rerun.go).
	if err := s.withCurrentNetworkMode(func(mode string) error {
		dispatchLaunch(mode, true)
		return nil
	}); err != nil && callCtx.Err() == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Code:    "upstream_unavailable",
			Message: "Could not verify current network settings.",
		}, true)
	}
}

// The desktop approval reply extends the public plan and retains map key order.
func desktopDownloadReview(plan *jobs.DownloadRerun, mode, approval string) map[string]any {
	review := map[string]any{
		"kind": plan.Kind, "plan": plan.Plan, "mode": mode,
		"origins": plan.Origins, "files": plan.Files, "folders": plan.Folders,
		"download_bytes": plan.DownloadBytes,
	}
	if plan.Licences != nil {
		review["licences"] = *plan.Licences
	}
	if approval != "" {
		review["approval"] = approval
	}
	return review
}
