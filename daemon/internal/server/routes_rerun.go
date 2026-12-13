package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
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
	v1JobRerunRe     = regexp.MustCompile(`^/v1/jobs/[A-Za-z0-9-]+/rerun$`)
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
	// Format as UUIDv4-style string matching randomUUID() in job-rerun.ts.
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

func (s *Server) handleV1JobRerun(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "The desktop job bridge is only available on loopback.", Code: "bad_host"}, true)
		return
	}
	if r.Method != http.MethodPost {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Rerun does not accept query parameters.", Code: "usage"}, true)
		return
	}

	raw, err := io.ReadAll(io.LimitReader(r.Body, s.cfg.MaxBodyBytes+1))
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read request body.", Code: "bad_request"}, true)
		return
	}
	if int64(len(raw)) > s.cfg.MaxBodyBytes {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Request body is too large.", Code: "too_large"}, true)
		return
	}
	params, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, true)
		return
	}

	for key := range params {
		if _, ok := allowedRerunKeys[key]; !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
			return
		}
	}
	resumeVal, okResume := params["resume"].(bool)
	reviewVal := false
	if rawReview, hasReview := params["review"]; hasReview {
		b, ok := rawReview.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
			return
		}
		reviewVal = b
	}
	allowOnlineOnly := false
	if rawOnline, hasOnline := params["allowOnlineOnly"]; hasOnline {
		b, ok := rawOnline.(bool)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
			return
		}
		allowOnlineOnly = b
	}
	var onlineOnlyDigest string
	if rawDigest, hasDigest := params["onlineOnlyDigest"]; hasDigest {
		d, ok := rawDigest.(string)
		if !ok || !allowOnlineOnly || !sha256LowerHexRe.MatchString(d) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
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
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
			return
		}
		hasApproval = true
		approval = a
	}
	if !okResume || (reviewVal && resumeVal) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid job rerun request.", Code: "usage"}, true)
		return
	}

	// Capture ONE workspace snapshot for the entire authorization + dispatch sequence.
	ws := s.snapshotWorkspace()
	if ws.upstream == nil || ws.upstreamToken == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Upstream job server unavailable.", Code: "upstream_unavailable"}, true)
		return
	}

	proxyCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	// Serialize rerun with the job admission gate, matching job-server.ts.
	if ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
			defer func() { <-ws.admissionGate }()
		case <-proxyCtx.Done():
			return
		}
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, true)
		return
	}

	var approved rerunApproval
	var foundApproved bool
	if hasApproval {
		approved, foundApproved = s.rerunApprovals.take(approval)
	}

	pathname := r.URL.Path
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

	plan, planErr := s.readUpstreamRerunPlan(proxyCtx, ws, pathname, reviewQ.Encode())
	if planErr != nil {
		writeHTTPError(w, planErr, true)
		return
	}
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, true)
		return
	}

	if plan.kind == "online-only" && resumeVal {
		writeJSON(w, http.StatusConflict, plan.disclosure)
		return
	}
	if (plan.kind == "offline" || plan.kind == "online-only") && !hasApproval && !reviewVal {
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodPost,
			upstreamPath:        pathname,
			upstreamQuery:       offlineQ.Encode(),
			headers:             make(http.Header),
			jobServerErrorShape: true,
			useAdmissionGate:    false, // already holding admissionGate above
			workspace:           &ws,   // pinned to the same workspace snapshot & generation
		})
		return
	}
	if plan.kind != "public-download" || (!resumeVal && !reviewVal) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Open the original tool to review this job.", Code: "job_rerun_original_tool"}, true)
		return
	}

	// Serialize the final network mode check, approval verification/issuance, and approved
	// download POST admission with app-settings writes (matching withCurrentNetworkMode).
	if err := s.withCurrentNetworkMode(func(mode string) error {
		if proxyCtx.Err() != nil {
			return proxyCtx.Err()
		}
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, true)
			return nil
		}
		if mode == "off" {
			writeRerunConsentReply(w, plan, "blocked", "")
			return nil
		}
		if foundApproved &&
			approved.generation == ws.generation &&
			approved.path == pathname &&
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
				upstreamPath:        pathname,
				upstreamQuery:       dispatchQ.Encode(),
				headers:             make(http.Header),
				jobServerErrorShape: true,
				useAdmissionGate:    false, // already holding admissionGate above
				workspace:           &ws,   // pinned to the same workspace snapshot & generation
			})
			return nil
		}

		ticket, err := s.rerunApprovals.put(rerunApproval{
			generation: ws.generation,
			path:       pathname,
			plan:       plan.plan,
			mode:       mode,
			review:     reviewVal,
			expires:    s.rerunApprovals.now().Add(rerunApprovalLifetime),
		})
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not issue rerun approval.", Code: "job_rerun_unavailable"}, true)
			return nil
		}
		writeRerunConsentReply(w, plan, mode, ticket)
		return nil
	}); err != nil && proxyCtx.Err() == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Could not verify current network settings.", Code: "job_rerun_unavailable"}, true)
	}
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

func (s *Server) effectiveNetworkModeFromSettings(settings map[string]any) string {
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
	return string(defaultRerunPolicy.EffectiveNetworkMode(policy.NetworkSettings{
		Consent:      policy.DesktopConsentAccepted,
		Mode:         policy.NetworkPreference(pref),
		DetectedCost: policy.NetworkCostUnknown,
	}))
}

// withCurrentNetworkMode holds the shared app-settings lock across the final mode
// evaluation and dispatch of an approved download POST, matching network-settings.ts.
func (s *Server) withCurrentNetworkMode(fn func(mode string) error) error {
	if s.cfg.AppSettingsFilePath == "" {
		s.appSettingsMu.RLock()
		defer s.appSettingsMu.RUnlock()
		return fn(s.effectiveNetworkModeFromSettings(s.inMemoryAppSettings))
	}
	return auth.WithSettingsFileLock(s.cfg.AppSettingsFilePath, func(target string) error {
		settings, _, _ := readAppSettingsFile(target)
		return fn(s.effectiveNetworkModeFromSettings(settings))
	})
}
