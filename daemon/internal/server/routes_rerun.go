package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	defaultRerunPolicy    = policy.Default()
	defaultRerunLimits    = defaultRerunPolicy.Limits.Jobs
	rerunApprovalLifetime = time.Duration(defaultRerunLimits.RerunApprovalLifetimeSeconds) * time.Second
	maxRerunApprovals     = defaultRerunLimits.MaxRerunApprovals
	maxRerunPlanBytes     = defaultRerunLimits.MaxRerunPlanBytes
)

var (
	v1JobRerunRe     = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/rerun$`)
	sha256LowerHexRe = regexp.MustCompile(`^[a-f0-9]{64}$`)
	allowedRerunKeys = map[string]struct{}{
		"resume":           {},
		"approval":         {},
		"review":           {},
		"allowOnlineOnly":  {},
		"onlineOnlyDigest": {},
	}
)

type rerunApproval struct {
	generation uint64
	path       string
	plan       string
	mode       string
	review     bool
	expires    time.Time
}

type rerunApprovalStore struct {
	mu    sync.Mutex
	order []string
	items map[string]rerunApproval
	now   func() time.Time
}

func newRerunApprovalStore(nowFn func() time.Time) *rerunApprovalStore {
	if nowFn == nil {
		nowFn = time.Now
	}
	return &rerunApprovalStore{
		items: make(map[string]rerunApproval),
		now:   nowFn,
	}
}

func (st *rerunApprovalStore) take(ticket string) (rerunApproval, bool) {
	st.mu.Lock()
	defer st.mu.Unlock()
	app, ok := st.items[ticket]
	if !ok {
		return rerunApproval{}, false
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

func (st *rerunApprovalStore) put(app rerunApproval) (string, error) {
	var raw [16]byte
	if _, err := rand.Read(raw[:]); err != nil {
		return "", err
	}
	// Format as a lowercase UUIDv4 string.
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
	for len(st.order) >= maxRerunApprovals {
		oldest := st.order[0]
		st.order = st.order[1:]
		delete(st.items, oldest)
	}
	st.items[ticket] = app
	st.order = append(st.order, ticket)
	return ticket, nil
}

type rerunPlan struct {
	kind          string
	disclosure    map[string]any
	plan          string
	origins       []string
	files         []string
	folders       []string
	downloadBytes *int64
	licences      []string
}

func (s *Server) handleV1JobRerunGet(w http.ResponseWriter, r *http.Request, info requestAuthInfo, ws workspaceSnapshot) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "The desktop job bridge is only available on loopback.", Code: "bad_host"}, true)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
		return
	}
	m := v1JobRerunRe.FindStringSubmatch(r.URL.Path)
	if m == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
		return
	}
	wf, ok := s.preflight.(jobs.JobWorkflowEvaluator)
	if !ok || wf == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Rerun preflight is unavailable.", Code: "upstream_unavailable"}, true)
		return
	}
	origSnap, err := ws.nativeJobs.Get(m[1])
	if err != nil {
		writeJobsError(w, err, true)
		return
	}
	allowOnlineOnly := queryFlag(r, "allow_online_only")
	onlineOnlyDigest := r.URL.Query().Get("online_only_digest")
	if r.URL.Query().Has("online_only_digest") && (!allowOnlineOnly || !sha256LowerHexRe.MatchString(onlineOnlyDigest)) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
		return
	}
	review := queryFlag(r, "download") || queryFlag(r, "review")
	pctx := s.buildPreflightContextForWorkspace(ws, true)
	plan, err := wf.DescribeRerun(r.Context(), jobs.RerunPlanRequest{
		Job:              snapshotToPreflightJobMap(origSnap),
		Review:           review,
		AllowOnlineOnly:  allowOnlineOnly,
		OnlineOnlyDigest: onlineOnlyDigest,
		Context:          pctx,
	})
	if err != nil {
		writeJobsError(w, err, true)
		return
	}
	writeJSON(w, http.StatusOK, plan)
}

func (s *Server) handleV1JobRerun(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	m := v1JobRerunRe.FindStringSubmatch(r.URL.Path)
	if m == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
		return
	}
	s.handleJobRerun(w, r, info, m[1], true)
}

func (s *Server) handleJobRerun(w http.ResponseWriter, r *http.Request, info requestAuthInfo, jobID string, jobServerErrorShape bool) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		code := "desktop_only"
		msg := "Job reruns are only available on this computer."
		if jobServerErrorShape {
			code = "bad_host"
			msg = "The desktop job bridge is only available on loopback."
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: msg, Code: code}, jobServerErrorShape)
		return
	}
	if r.Method != http.MethodPost {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, jobServerErrorShape)
		return
	}
	if r.URL.RawQuery != "" && !s.cfg.CLIOnly {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Rerun does not accept query parameters.", Code: "usage"}, jobServerErrorShape)
		return
	}

	raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}, jobServerErrorShape)
		return
	}
	if int64(len(raw)) > s.cfg.MaxBodyBytes {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}, jobServerErrorShape)
		return
	}
	params, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}

	if r.URL.RawQuery != "" {
		if len(params) != 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Rerun options must use either query parameters or a body.", Code: "usage"}, jobServerErrorShape)
			return
		}
		q, herr := validateAllowedQueryParams(r.URL.RawQuery, map[string]struct{}{"resume": {}, "offline": {}, "review": {}, "allow_online_only": {}, "online_only_digest": {}})
		if herr != nil {
			writeHTTPError(w, herr, jobServerErrorShape)
			return
		}
		for key, values := range q {
			if key != "online_only_digest" && values[0] != "0" && values[0] != "1" {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid rerun flag.", Code: "usage"}, jobServerErrorShape)
				return
			}
		}
	}
	for key := range params {
		if _, ok := allowedRerunKeys[key]; !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
			return
		}
	}
	resumeVal, okResume := params["resume"].(bool)
	reviewVal := false
	allowOnlineOnly := false
	var onlineOnlyDigest string
	if s.cfg.CLIOnly && len(params) == 0 {
		resumeVal = queryFlag(r, "resume")
		okResume = true
		reviewVal = queryFlag(r, "review")
		allowOnlineOnly = queryFlag(r, "allow_online_only")
		if rawDigest := r.URL.Query().Get("online_only_digest"); r.URL.Query().Has("online_only_digest") {
			if !allowOnlineOnly || !sha256LowerHexRe.MatchString(rawDigest) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
				return
			}
			onlineOnlyDigest = rawDigest
		}
	}
	if rawReview, hasReview := params["review"]; hasReview {
		b, ok := rawReview.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
			return
		}
		reviewVal = b
	}
	if rawOnline, hasOnline := params["allowOnlineOnly"]; hasOnline {
		b, ok := rawOnline.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
			return
		}
		allowOnlineOnly = b
	}
	if rawDigest, hasDigest := params["onlineOnlyDigest"]; hasDigest {
		d, ok := rawDigest.(string)
		if !ok || !allowOnlineOnly || !sha256LowerHexRe.MatchString(d) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
			return
		}
		onlineOnlyDigest = d
	}
	var (
		hasApproval bool
		approval    string
	)
	if rawApp, exists := params["approval"]; exists {
		a, ok := rawApp.(string)
		if !ok || (!resumeVal && !reviewVal) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
			return
		}
		hasApproval = true
		approval = a
	}
	if !okResume || (reviewVal && resumeVal) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, jobServerErrorShape)
		return
	}

	// Capture ONE workspace snapshot for the entire authorization + dispatch sequence.
	owner := s.acquireRequestWorkspace(w, jobServerErrorShape)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	useUpstream := ws.upstream != nil && ws.upstreamToken != ""
	if !useUpstream && (ws.nativeJobs == nil || s.preflight == nil) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Upstream job server unavailable.", Code: "upstream_unavailable"}, jobServerErrorShape)
		return
	}

	proxyCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	// Serialize rerun with the job admission gate.
	if ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
			defer func() { <-ws.admissionGate }()
		case <-proxyCtx.Done():
			return
		}
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
		return
	}

	var approved rerunApproval
	var foundApproved bool
	if hasApproval {
		approved, foundApproved = s.rerunApprovals.take(approval)
	}

	// Bind single-use approval tickets to the canonical /v1/jobs/{id}/rerun path.
	canonicalPath := "/v1/jobs/" + jobID + "/rerun"

	if !useUpstream {
		s.handleNativeJobRerun(
			w, r, proxyCtx, ws, jobID, canonicalPath,
			resumeVal, reviewVal, allowOnlineOnly, onlineOnlyDigest,
			hasApproval, foundApproved, approved, jobServerErrorShape,
		)
		return
	}

	offlineQ := url.Values{"offline": {"1"}}
	if resumeVal {
		offlineQ.Set("resume", "1")
	}
	if allowOnlineOnly {
		offlineQ.Set("allow_online_only", "1")
		if onlineOnlyDigest != "" {
			offlineQ.Set("online_only_digest", onlineOnlyDigest)
		}
	}

	reviewQ := url.Values{}
	if reviewVal {
		reviewQ.Set("download", "1")
	}
	if resumeVal && allowOnlineOnly {
		reviewQ.Set("allow_online_only", "1")
		if onlineOnlyDigest != "" {
			reviewQ.Set("online_only_digest", onlineOnlyDigest)
		}
	}

	plan, planErr := s.readUpstreamRerunPlan(proxyCtx, ws, canonicalPath, reviewQ.Encode())
	if planErr != nil {
		writeHTTPError(w, planErr, jobServerErrorShape)
		return
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
		return
	}

	if plan.kind == "online-only" && resumeVal {
		writeJSON(w, http.StatusConflict, plan.disclosure)
		return
	}
	if (plan.kind == "offline" || plan.kind == "online-only") && !hasApproval && !reviewVal {
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodPost,
			upstreamPath:        canonicalPath,
			upstreamQuery:       offlineQ.Encode(),
			headers:             make(http.Header),
			jobServerErrorShape: jobServerErrorShape,
			useAdmissionGate:    false, // already holding admissionGate above
			workspace:           owner, // pinned to the same workspace snapshot & generation
		})
		return
	}
	if plan.kind != "public-download" || (!resumeVal && !reviewVal) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Open the original tool to review this job.", Code: "job_rerun_original_tool"}, jobServerErrorShape)
		return
	}

	// Serialize the final network mode check, approval verification/issuance, and approved
	// download POST admission with app-settings writes (matching withCurrentNetworkMode).
	if err := s.withCurrentNetworkMode(func(mode string) error {
		if proxyCtx.Err() != nil {
			return proxyCtx.Err()
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
			return nil
		}
		if mode == "off" {
			writeRerunConsentReply(w, plan, "blocked", "")
			return nil
		}
		if foundApproved &&
			approved.generation == ws.generation &&
			approved.path == canonicalPath &&
			approved.plan == plan.plan &&
			approved.mode == mode &&
			approved.review == reviewVal &&
			approved.expires.After(s.rerunApprovals.now()) {
			dispatchQ := url.Values{
				"download": {"1"},
				"network":  {mode},
				"plan":     {plan.plan},
			}
			if resumeVal {
				dispatchQ.Set("resume", "1")
			}
			if mode == "low" {
				dispatchQ.Set("allow_large_download", "1")
			}
			if allowOnlineOnly {
				dispatchQ.Set("allow_online_only", "1")
			}
			if onlineOnlyDigest != "" {
				dispatchQ.Set("online_only_digest", onlineOnlyDigest)
			}
			s.forwardToUpstream(w, r, upstreamForwardSpec{
				method:              http.MethodPost,
				upstreamPath:        canonicalPath,
				upstreamQuery:       dispatchQ.Encode(),
				headers:             make(http.Header),
				jobServerErrorShape: jobServerErrorShape,
				useAdmissionGate:    false, // already holding admissionGate above
				workspace:           owner, // pinned to the same workspace snapshot & generation
			})
			return nil
		}

		ticket, err := s.rerunApprovals.put(rerunApproval{
			generation: ws.generation,
			path:       canonicalPath,
			plan:       plan.plan,
			mode:       mode,
			review:     reviewVal,
			expires:    s.rerunApprovals.now().Add(rerunApprovalLifetime),
		})
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not issue rerun approval.", Code: "job_rerun_unavailable"}, jobServerErrorShape)
			return nil
		}
		writeRerunConsentReply(w, plan, mode, ticket)
		return nil
	}); err != nil && proxyCtx.Err() == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Could not verify current network settings.", Code: "job_rerun_unavailable"}, jobServerErrorShape)
	}
}

func (s *Server) handleNativeJobRerun(
	w http.ResponseWriter,
	r *http.Request,
	ctx context.Context,
	ws workspaceSnapshot,
	jobID string,
	canonicalPath string,
	resumeVal bool,
	reviewVal bool,
	allowOnlineOnly bool,
	onlineOnlyDigest string,
	hasApproval bool,
	foundApproved bool,
	approved rerunApproval,
	jobServerErrorShape bool,
) {
	wf, ok := s.preflight.(jobs.JobWorkflowEvaluator)
	if !ok || wf == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Job rerun preflight is unavailable.", Code: "job_rerun_unavailable"}, jobServerErrorShape)
		return
	}

	origSnap, err := ws.nativeJobs.Get(jobID)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}
	jobMap := snapshotToPreflightJobMap(origSnap)

	pctx := s.buildPreflightContextForWorkspace(ws, true)
	plan, planErr := s.readNativeRerunPlan(ctx, wf, jobMap, reviewVal, resumeVal && allowOnlineOnly, onlineOnlyDigest, pctx)
	if planErr != nil {
		writeHTTPError(w, planErr, jobServerErrorShape)
		return
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
		return
	}

	if plan.kind == "online-only" && resumeVal {
		writeJSON(w, http.StatusConflict, plan.disclosure)
		return
	}
	if (plan.kind == "offline" || plan.kind == "online-only") && !hasApproval && !reviewVal {
		s.dispatchNativeRerun(w, r, ctx, ws, origSnap, jobMap, wf, jobs.PrepareRerunRequest{
			Job:              jobMap,
			Resume:           resumeVal,
			Offline:          true,
			AllowOnlineOnly:  allowOnlineOnly,
			OnlineOnlyDigest: onlineOnlyDigest,
			Context:          pctx,
		}, jobServerErrorShape)
		return
	}
	if plan.kind != "public-download" || (!resumeVal && !reviewVal) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Open the original tool to review this job.", Code: "job_rerun_original_tool"}, jobServerErrorShape)
		return
	}

	if err := s.withCurrentNetworkMode(func(mode string) error {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
			return nil
		}
		if mode == "off" {
			writeRerunConsentReply(w, plan, "blocked", "")
			return nil
		}
		if foundApproved &&
			approved.generation == ws.generation &&
			approved.path == canonicalPath &&
			approved.plan == plan.plan &&
			approved.mode == mode &&
			approved.review == reviewVal &&
			approved.expires.After(s.rerunApprovals.now()) {
			dispatchCtx := pctx.Clone()
			dispatchCtx.Network = mode
			dispatchCtx.AllowLargeDownload = mode == "low"
			s.dispatchNativeRerun(w, r, ctx, ws, origSnap, jobMap, wf, jobs.PrepareRerunRequest{
				Job:                jobMap,
				Resume:             resumeVal,
				Offline:            false,
				Download:           true,
				Network:            mode,
				Plan:               plan.plan,
				AllowLargeDownload: mode == "low",
				AllowOnlineOnly:    allowOnlineOnly,
				OnlineOnlyDigest:   onlineOnlyDigest,
				Context:            dispatchCtx,
			}, jobServerErrorShape)
			return nil
		}

		ticket, err := s.rerunApprovals.put(rerunApproval{
			generation: ws.generation,
			path:       canonicalPath,
			plan:       plan.plan,
			mode:       mode,
			review:     reviewVal,
			expires:    s.rerunApprovals.now().Add(rerunApprovalLifetime),
		})
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not issue rerun approval.", Code: "job_rerun_unavailable"}, jobServerErrorShape)
			return nil
		}
		writeRerunConsentReply(w, plan, mode, ticket)
		return nil
	}); err != nil && ctx.Err() == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Could not verify current network settings.", Code: "job_rerun_unavailable"}, jobServerErrorShape)
	}
}

func (s *Server) readNativeRerunPlan(
	ctx context.Context,
	wf jobs.JobWorkflowEvaluator,
	jobMap map[string]any,
	review bool,
	allowOnlineOnly bool,
	onlineOnlyDigest string,
	pctx jobs.PreflightContext,
) (rerunPlan, error) {
	badPlan := &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the rerun plan from the local CLI.", Code: "job_rerun_unavailable"}
	reqDigest := ""
	if allowOnlineOnly {
		reqDigest = onlineOnlyDigest
	}
	parsed, err := wf.DescribeRerun(ctx, jobs.RerunPlanRequest{
		Job:              jobMap,
		Review:           review,
		AllowOnlineOnly:  allowOnlineOnly,
		OnlineOnlyDigest: reqDigest,
		Context:          pctx,
	})
	if err != nil {
		var reqErr *jobs.RequestError
		if errors.As(err, &reqErr) && reqErr != nil {
			if reqErr.Status == http.StatusNotFound {
				return rerunPlan{}, &auth.HTTPError{Status: http.StatusNotFound, Message: "Job not found.", Code: "unknown_job"}
			}
			if reqErr.Status == defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus() && defaultDesktopPolicy.IsOnlineOnlyRefusalCode(reqErr.Code) {
				return rerunPlan{kind: "online-only", disclosure: reqErr.ToPayload()}, nil
			}
			if reqErr.Status == http.StatusForbidden || reqErr.Status == http.StatusConflict {
				return rerunPlan{}, &auth.HTTPError{Status: reqErr.Status, Message: "Open the original tool to review this job.", Code: "job_rerun_original_tool"}
			}
		}
		return rerunPlan{}, badPlan
	}
	return parseRerunPlanMap(parsed, badPlan)
}

func (s *Server) dispatchNativeRerun(
	w http.ResponseWriter,
	r *http.Request,
	ctx context.Context,
	ws workspaceSnapshot,
	origSnap *jobs.JobSnapshot,
	_ map[string]any,
	wf jobs.JobWorkflowEvaluator,
	req jobs.PrepareRerunRequest,
	jobServerErrorShape bool,
) {
	if req.Offline {
		req.Context.Network = "off"
		req.Context.AllowLargeDownload = false
	}

	wsLease, lerr := ws.nativeJobs.HoldWorkspace()
	if lerr != nil {
		writeJobsError(w, lerr, jobServerErrorShape)
		return
	}
	leaseTransferred := false
	defer func() {
		if !leaseTransferred && wsLease != nil {
			wsLease.Release()
		}
	}()

	var rerunJobID string
	if !req.Resume && (origSnap.IsolatedOutdir() || jobs.NeedsPreGeneratedJobID(origSnap.Op(), origSnap.Origin())) {
		genID, gerr := jobs.GenerateUUIDv4()
		if gerr != nil {
			writeJobsError(w, gerr, jobServerErrorShape)
			return
		}
		rerunJobID = genID
		req.JobID = rerunJobID
	}

	sub, err := wf.PrepareRerun(ctx, req)
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, jobServerErrorShape)
		return
	}
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	approvedOnlineOnly, err := jobs.ValidateSubmissionAdmission(sub, req.Context, req.AllowOnlineOnly, req.OnlineOnlyDigest)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	kind := sub.Kind
	if kind == "" {
		kind = jobs.KindJob
	}
	var approvedPlan *string
	if sub.ApprovedDownloadPlan != nil {
		p := *sub.ApprovedDownloadPlan
		approvedPlan = &p
	} else if req.Plan != "" {
		p := req.Plan
		approvedPlan = &p
	}

	leaseTransferred = true
	snap, err := ws.nativeJobs.Submit(jobs.SubmitRequest{
		ID:                   rerunJobID,
		Op:                   sub.Op,
		Kind:                 kind,
		Params:               sub.Params,
		WriteFolders:         sub.WriteFolders,
		IsolatedOutdir:       sub.IsolatedOutdir,
		Card:                 origSnap.Card(),
		RerunOf:              origSnap.ID(),
		ApprovedDownloadPlan: approvedPlan,
		ApprovedOnlineOnly:   approvedOnlineOnly,
		Origin:               origSnap.Origin(),
		HeldWorkspaceLease:   wsLease,
	})
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}
	writeJSON(w, http.StatusAccepted, snap.View(jobs.ViewOptions{}))
}

func parseRerunPlanMap(parsed map[string]any, badPlan error) (rerunPlan, error) {
	kind, _ := parsed["kind"].(string)
	if kind == "offline" {
		return rerunPlan{kind: "offline"}, nil
	}
	if kind == "public-download" {
		planHash, _ := parsed["plan"].(string)
		origins, okO := nonEmptyStringList(parsed["origins"])
		files, okF := nonEmptyStringList(parsed["files"])
		folders, okD := nonEmptyStringList(parsed["folders"])
		if sha256LowerHexRe.MatchString(planHash) && okO && okF && okD {
			var dlBytes *int64
			if rawBytes, ok := parsed["download_bytes"].(float64); ok && rawBytes > 0 {
				v := int64(rawBytes)
				dlBytes = &v
			} else if rawInt, ok := parsed["download_bytes"].(int64); ok && rawInt > 0 {
				v := rawInt
				dlBytes = &v
			}
			licences, _ := nonEmptyStringList(parsed["licences"])
			return rerunPlan{
				kind:          "public-download",
				plan:          planHash,
				origins:       origins,
				files:         files,
				folders:       folders,
				downloadBytes: dlBytes,
				licences:      licences,
			}, nil
		}
	}
	return rerunPlan{}, badPlan
}

func writeRerunConsentReply(w http.ResponseWriter, plan rerunPlan, mode, approval string) {
	blocked := mode == "blocked"
	status := http.StatusConflict
	code := "job_network_consent_required"
	message := "Review the public download before continuing."
	if blocked {
		status = http.StatusForbidden
		code = "job_network_blocked"
		message = "Current network settings do not allow this transfer."
	}
	consent := map[string]any{
		"mode":          mode,
		"origins":       plan.origins,
		"files":         plan.files,
		"folders":       plan.folders,
		"downloadBytes": plan.downloadBytes,
	}
	if approval != "" {
		consent["approval"] = approval
	}
	if len(plan.licences) > 0 {
		consent["licences"] = plan.licences
	}
	writeJSON(w, status, map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": message,
		},
		"consent": consent,
	})
}

func (s *Server) readUpstreamRerunPlan(ctx context.Context, ws workspaceSnapshot, pathname, rawQuery string) (rerunPlan, error) {
	badPlan := &auth.HTTPError{Status: http.StatusBadGateway, Message: "Could not read the rerun plan from the local CLI.", Code: "job_rerun_unavailable"}

	reqCtx, cancel := context.WithTimeout(ctx, s.cfg.UpstreamResponseHeaderTimeout)
	defer cancel()

	targetURL := url.URL{
		Scheme:   ws.upstream.Scheme,
		Host:     ws.upstream.Host,
		Path:     pathname,
		RawQuery: rawQuery,
	}
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, targetURL.String(), nil)
	if err != nil {
		return rerunPlan{}, badPlan
	}
	req.Header.Set("Authorization", "Bearer "+ws.upstreamToken)

	resp, err := s.upstreamClient.Do(req)
	if err != nil {
		return rerunPlan{}, badPlan
	}
	defer resp.Body.Close()

	data, err := io.ReadAll(io.LimitReader(resp.Body, maxRerunPlanBytes+1))
	if err != nil || int64(len(data)) > maxRerunPlanBytes {
		return rerunPlan{}, badPlan
	}

	var parsed map[string]any
	if err := json.Unmarshal(data, &parsed); err != nil || parsed == nil {
		if resp.StatusCode == http.StatusNotFound {
			return rerunPlan{}, &auth.HTTPError{Status: http.StatusNotFound, Message: "Job not found.", Code: "unknown_job"}
		}
		return rerunPlan{}, badPlan
	}

	if resp.StatusCode != http.StatusOK {
		if resp.StatusCode == http.StatusNotFound {
			return rerunPlan{}, &auth.HTTPError{Status: http.StatusNotFound, Message: "Job not found.", Code: "unknown_job"}
		}
		if resp.StatusCode == defaultDesktopPolicy.OnlineOnlyRefusalHTTPStatus() {
			if errObj, ok := parsed["error"].(map[string]any); ok {
				if code, _ := errObj["code"].(string); defaultDesktopPolicy.IsOnlineOnlyRefusalCode(code) {
					return rerunPlan{kind: "online-only", disclosure: parsed}, nil
				}
			}
		}
		if resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusConflict {
			return rerunPlan{}, &auth.HTTPError{Status: resp.StatusCode, Message: "Open the original tool to review this job.", Code: "job_rerun_original_tool"}
		}
		return rerunPlan{}, badPlan
	}

	return parseRerunPlanMap(parsed, badPlan)
}

func nonEmptyStringList(v any) ([]string, bool) {
	raw, ok := v.([]any)
	if !ok || len(raw) == 0 {
		return nil, false
	}
	out := make([]string, len(raw))
	for i, item := range raw {
		s, ok := item.(string)
		if !ok {
			return nil, false
		}
		out[i] = s
	}
	return out, true
}

func (s *Server) effectiveNetworkModeFromSettings(settings map[string]any, detectedCost string) string {
	if s.cfg.EffectiveNetworkMode != nil {
		if mode, ok := defaultRerunPolicy.ParseNetworkMode(s.cfg.EffectiveNetworkMode()); ok {
			return string(mode)
		}
	}
	// Default offline per AGENTS.md and network-settings.ts when consent is pending/deferred or unconfigured.
	consent, _ := settings["networkConsent"].(string)
	if consent != string(policy.DesktopConsentAccepted) {
		return string(defaultRerunPolicy.NetworkLinks.NetworkModes.PendingEffectiveMode)
	}
	pref, _ := settings["networkMode"].(string)
	cost := policy.NetworkCost(detectedCost)
	if cost != policy.NetworkCostUnconstrained && cost != policy.NetworkCostConstrained && cost != policy.NetworkCostUnknown {
		cost = policy.NetworkCostUnknown
	}
	return string(defaultRerunPolicy.EffectiveNetworkMode(policy.NetworkSettings{
		Consent:      policy.DesktopConsentAccepted,
		Mode:         policy.NetworkPreference(pref),
		DetectedCost: cost,
	}))
}

// withCurrentNetworkMode holds the shared app-settings lock across the final mode
// evaluation and dispatch of an approved download POST, matching network-settings.ts.
func (s *Server) withCurrentNetworkMode(fn func(mode string) error) error {
	detectedCost := s.detectNetworkCost()
	if s.cfg.AppSettingsFilePath == "" {
		s.appSettingsMu.RLock()
		defer s.appSettingsMu.RUnlock()
		return fn(s.effectiveNetworkModeFromSettings(s.inMemoryAppSettings, detectedCost))
	}
	return auth.WithSettingsFileLock(s.cfg.AppSettingsFilePath, func(target string) error {
		settings, _, _ := readAppSettingsFile(target)
		return fn(s.effectiveNetworkModeFromSettings(settings, detectedCost))
	})
}
