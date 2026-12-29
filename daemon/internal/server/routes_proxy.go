package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var photoMaxBodyBytes = policy.Default().Limits.PersonPhoto.MaxBytes

func makePhotoTypeSet(items []string) map[string]struct{} {
	out := make(map[string]struct{}, len(items))
	for _, item := range items {
		out[item] = struct{}{}
	}
	return out
}

var (
	// Strict /api/next/* subset directly backed by shipped Python /v1 routes.
	// Routes requiring Node-side result/artifact adapters (outputs, relatedness, report, variants)
	// are explicitly deferred until those adapters are ported.
	nextJobReadRe    = regexp.MustCompile(`^/api/next/jobs/([A-Za-z0-9-]+)$`)
	nextJobEventsRe  = regexp.MustCompile(`^/api/next/jobs/([A-Za-z0-9-]+)/events$`)
	lastEventIDRe    = regexp.MustCompile(`^\d{1,15}$`)
	altOutputQueryRe = regexp.MustCompile(`^allow_online_only=1(?:&online_only_digest=[a-f0-9]{64})?$`)

	// Strict desktop /v1/* route patterns.
	v1OperationRe               = regexp.MustCompile(`^/v1/ops/[a-z0-9-]+(?:/[a-z0-9-]+)*$`)
	v1JobRe                     = regexp.MustCompile(`^/v1/jobs/[A-Za-z0-9-]+$`)
	v1JobEventsRe               = regexp.MustCompile(`^/v1/jobs/[A-Za-z0-9-]+/events$`)
	v1JobLogRe                  = regexp.MustCompile(`^/v1/jobs/[A-Za-z0-9-]+/log$`)
	v1JobCoverageRe             = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/coverage$`)
	v1AlternateOutputRe         = regexp.MustCompile(`^/v1/jobs/([A-Za-z0-9-]+)/alternate-output$`)
	v1WorkingCopyRe             = regexp.MustCompile(`^/v1/working-copies/[a-f0-9]{64}$`)
	v1JobHistoryEntryRe         = regexp.MustCompile(`^/v1/job-history/[A-Za-z0-9-]+$`)
	v1LibraryPersonEditRe       = regexp.MustCompile(`^/v1/library/people/(?:[a-f0-9]{32}|[a-f0-9]{64})(?:/(?:remove|primary))?$`)
	v1LibraryPersonPhotoRe      = regexp.MustCompile(`^/v1/library/people/(?:[a-f0-9]{32}|[a-f0-9]{64})/photo$`)
	v1LibraryRemovableOutputsRe = regexp.MustCompile(`^/v1/library/people/(?:[a-f0-9]{32}|[a-f0-9]{64})/removable-outputs$`)
	v1LibraryVisibilityRe       = regexp.MustCompile(`^/v1/library/files/[a-f0-9]{64}/(?:visibility|origin|person)$`)
	v1LibraryDeepScanRe         = regexp.MustCompile(`^/v1/library/scan/[a-f0-9]{32}$`)

	v1ExactReads = map[string]struct{}{
		"/v1/ops":            {},
		"/v1/system":         {},
		"/v1/library":        {},
		"/v1/disks":          {},
		"/v1/browse":         {},
		"/v1/jobs":           {},
		"/v1/manifest":       {},
		"/v1/job-history":    {},
		"/v1/working-copies": {},
	}
	v1ExactPosts = map[string]struct{}{
		"/v1/estimate":                 {},
		"/v1/jobs/analysis-batch":      {},
		"/v1/job-history/remove":       {},
		"/v1/library/register":         {},
		"/v1/library/scan":             {},
		"/v1/library/import":           {},
		"/v1/library/people":           {},
		"/v1/library/suggest":          {},
		"/v1/library/files/visibility": {},
		"/v1/library/files/origin":     {},
	}
	allowedUpstreamResponseTypes = map[string]struct{}{
		"application/json":  {},
		"text/event-stream": {},
		"text/plain":        {},
	}
	allowedProxyPhotoTypes = makePhotoTypeSet(policy.Default().Limits.PersonPhoto.AllowedMediaTypes)
)

func isNextProxyPath(pathname string) bool {
	return pathname == "/api/next/library" ||
		pathname == "/api/next/jobs" ||
		nextJobReadRe.MatchString(pathname) ||
		nextJobEventsRe.MatchString(pathname)
}

func isRawPathClean(r *http.Request) bool {
	if r.URL.RawPath != "" && r.URL.RawPath != r.URL.Path {
		return false
	}
	if r.RequestURI != "" {
		rawPath, _, _ := strings.Cut(r.RequestURI, "?")
		if rawPath != r.URL.Path {
			return false
		}
	}
	return true
}

func hasRequestBody(r *http.Request) bool {
	return r.ContentLength > 0 || len(r.TransferEncoding) > 0
}

func isAllowedV1Route(method, pathname string) bool {
	if pathname == "/v1/ops/bam/verify-conversion" || pathname == "/v1/ops/bam/remove-source" {
		return method == http.MethodGet || method == http.MethodPost
	}
	if v1LibraryPersonPhotoRe.MatchString(pathname) {
		return method == http.MethodGet || method == http.MethodHead || method == http.MethodPost || method == http.MethodPut || method == http.MethodDelete
	}
	switch method {
	case http.MethodGet:
		if _, ok := v1ExactReads[pathname]; ok {
			return true
		}
		return v1OperationRe.MatchString(pathname) ||
			v1JobRe.MatchString(pathname) ||
			v1JobEventsRe.MatchString(pathname) ||
			v1JobLogRe.MatchString(pathname) ||
			v1JobCoverageRe.MatchString(pathname) ||
			v1LibraryRemovableOutputsRe.MatchString(pathname) ||
			v1LibraryDeepScanRe.MatchString(pathname)
	case http.MethodPost:
		if _, ok := v1ExactPosts[pathname]; ok {
			return true
		}
		return v1OperationRe.MatchString(pathname) ||
			v1AlternateOutputRe.MatchString(pathname) ||
			v1LibraryPersonEditRe.MatchString(pathname) ||
			v1LibraryVisibilityRe.MatchString(pathname)
	case http.MethodDelete:
		return pathname == "/v1/library/suggest" ||
			v1JobRe.MatchString(pathname) ||
			v1WorkingCopyRe.MatchString(pathname) ||
			v1JobHistoryEntryRe.MatchString(pathname) ||
			v1LibraryDeepScanRe.MatchString(pathname)
	default:
		return false
	}
}

func usesJobAdmissionGate(method, pathname string) bool {
	if method != http.MethodPost {
		return false
	}
	return v1OperationRe.MatchString(pathname) ||
		pathname == "/v1/jobs/analysis-batch" ||
		pathname == "/v1/library/suggest" ||
		v1AlternateOutputRe.MatchString(pathname)
}

func parseJSONObjectPreserveNumbers(data []byte) (map[string]any, *auth.HTTPError) {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 {
		return map[string]any{}, nil
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.UseNumber()
	var obj map[string]any
	if err := dec.Decode(&obj); err != nil || obj == nil {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Request body must be a JSON object.", Code: "invalid_json"}
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Request body must be a single JSON object.", Code: "invalid_json"}
	}
	return obj, nil
}

func applyOfflineParameters(pathname string, params map[string]any) map[string]any {
	if v1OperationRe.MatchString(pathname) {
		out := make(map[string]any, len(params)+1)
		for k, v := range params {
			out[k] = v
		}
		out["network"] = "off"
		return out
	}
	if pathname == "/v1/estimate" {
		if inner, ok := params["params"].(map[string]any); ok && inner != nil {
			out := make(map[string]any, len(params))
			for k, v := range params {
				out[k] = v
			}
			innerCopy := make(map[string]any, len(inner)+1)
			for k, v := range inner {
				innerCopy[k] = v
			}
			innerCopy["network"] = "off"
			out["params"] = innerCopy
			return out
		}
	}
	return params
}

func readPhotoUploadBody(r *http.Request) ([]byte, *auth.HTTPError) {
	if r.ContentLength > photoMaxBodyBytes {
		return nil, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Photo exceeds the 20 MiB size limit.", Code: "too_large"}
	}
	data, err := io.ReadAll(io.LimitReader(r.Body, photoMaxBodyBytes+1))
	if err != nil {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Could not read photo upload body.", Code: "bad_request"}
	}
	if int64(len(data)) > photoMaxBodyBytes {
		return nil, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Photo exceeds the 20 MiB size limit.", Code: "too_large"}
	}
	if len(data) == 0 {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Photo upload cannot be empty.", Code: "usage"}
	}
	return data, nil
}

func normalizeMediaType(raw string) string {
	first, _, _ := strings.Cut(raw, ";")
	return strings.ToLower(strings.TrimSpace(first))
}

func (s *Server) handleV1Proxy(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "The desktop job bridge is only available on loopback.", Code: "bad_host"}, true)
		return
	}

	pathname := r.URL.Path
	method := r.Method
	if !isRawPathClean(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
		return
	}

	// Slice 2 native /v1 routes handled directly by the Go daemon before generic upstream allow-listing.
	if pathname == "/v1/viewer-file" {
		s.handleViewerFile(w, r, info)
		return
	}
	var rerunOwner *workspaceLease
	if v1JobRerunRe.MatchString(pathname) {
		if method == http.MethodPost {
			s.handleV1JobRerun(w, r, info)
			return
		}
		if method == http.MethodGet {
			rerunOwner = s.acquireRequestWorkspace(w, true)
			if rerunOwner == nil {
				return
			}
			defer rerunOwner.Release()
			ws := rerunOwner.mustSnapshot()
			if ws.upstream == nil && ws.nativeJobs != nil && s.preflight != nil {
				s.handleV1JobRerunGet(w, r, info, ws)
				return
			}
		}
	}
	if !s.cfg.CLIOnly && method == http.MethodGet && pathname == "/v1/browse" && r.URL.Query().Has("picker") {
		s.handleV1BrowsePicker(w, r, info)
		return
	}
	if method == http.MethodGet {
		if m := v1JobArtifactRe.FindStringSubmatch(pathname); m != nil {
			if hasRequestBody(r) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
				return
			}
			s.handleSavedArtifactRoute(w, r, m[1], m[2], true, true)
			return
		}
		if m := v1JobCoverageRe.FindStringSubmatch(pathname); m != nil {
			if hasRequestBody(r) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
				return
			}
			s.handleJobCoverage(w, r, m[1], true, true)
			return
		}
	}

	// Phase 2 native Go job manager, SSE hub, and operations/preflight routes (when configured).
	if s.handleNativeV1Jobs(w, r, info) {
		return
	}
	if s.handleNativeV1Ops(w, r, info) {
		return
	}
	// Phase 3 native Go library scanner route (when configured).
	if s.handleNativeV1Library(w, r, info) {
		return
	}

	if !isAllowedV1Route(method, pathname) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
		return
	}
	if method != http.MethodPost && method != http.MethodPut && hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, true)
		return
	}

	rawQuery := r.URL.RawQuery
	photoRoute := v1LibraryPersonPhotoRe.MatchString(pathname)
	photoUpload := (method == http.MethodPost || method == http.MethodPut) && photoRoute
	photoRead := (method == http.MethodGet || method == http.MethodHead) && photoRoute

	// Enforce per-route query restrictions.
	switch {
	case pathname == "/v1/working-copies" || v1WorkingCopyRe.MatchString(pathname):
		if rawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Working copies do not accept query parameters.", Code: "usage"}, true)
			return
		}
	case pathname == "/v1/job-history/remove" || v1JobHistoryEntryRe.MatchString(pathname):
		if rawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Job history removal does not accept query parameters.", Code: "usage"}, true)
			return
		}
	case v1LibraryDeepScanRe.MatchString(pathname):
		if rawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Folder scans do not accept query parameters.", Code: "usage"}, true)
			return
		}
	case v1LibraryRemovableOutputsRe.MatchString(pathname):
		if rawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Removable outputs preview does not accept query parameters.", Code: "usage"}, true)
			return
		}
	case v1AlternateOutputRe.MatchString(pathname):
		if rawQuery != "" && rawQuery != "check=1" && !altOutputQueryRe.MatchString(rawQuery) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Alternate output only accepts the preflight or online-only approval.", Code: "usage"}, true)
			return
		}
	case photoUpload || (method == http.MethodDelete && photoRoute):
		if rawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This photo route does not accept query parameters.", Code: "usage"}, true)
			return
		}
	case pathname == "/v1/browse":
		if r.URL.Query().Has("picker") {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "No matching desktop job route.", Code: "not_found"}, true)
			return
		}
	}

	// Build strict allow-listed upstream query and headers.
	upstreamQuery := rawQuery
	if pathname == "/v1/estimate" {
		upstreamQuery = "check_dependencies=1"
		if r.URL.Query().Get("caller_checks") == "1" {
			upstreamQuery += "&caller_checks=1"
		}
	} else if pathname == "/v1/library" && method == http.MethodGet && r.URL.Query().Has("stale_ok") {
		q := r.URL.Query()
		if vals := q["stale_ok"]; len(vals) == 1 && vals[0] == "1" {
			q.Del("stale_ok")
			upstreamQuery = q.Encode()
		}
	} else if photoRead {
		q := url.Values{}
		src := r.URL.Query()
		if v := src.Get("v"); src.Has("v") {
			q.Set("v", v)
		}
		if size := src.Get("size"); src.Has("size") {
			q.Set("size", size)
		}
		upstreamQuery = q.Encode()
	}

	upstreamHeaders := make(http.Header)
	var bodyBytes []byte
	if photoUpload {
		var herr *auth.HTTPError
		bodyBytes, herr = readPhotoUploadBody(r)
		if herr != nil {
			writeHTTPError(w, herr, true)
			return
		}
		mt := normalizeMediaType(r.Header.Get("Content-Type"))
		if _, ok := allowedProxyPhotoTypes[mt]; ok || mt == "application/octet-stream" {
			upstreamHeaders.Set("Content-Type", mt)
		} else {
			upstreamHeaders.Set("Content-Type", "application/octet-stream")
		}
	} else if method == http.MethodPost {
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
		encoded, err := json.Marshal(applyOfflineParameters(pathname, params))
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode request body."}, true)
			return
		}
		bodyBytes = encoded
		upstreamHeaders.Set("Content-Type", "application/json")
	}

	if method == http.MethodPost && (v1OperationRe.MatchString(pathname) || v1AlternateOutputRe.MatchString(pathname)) {
		if jobID := r.Header.Get("X-WGSE-Job-ID"); jobID != "" {
			upstreamHeaders.Set("X-WGSE-Job-ID", jobID)
		}
	}
	if method == http.MethodPost && v1OperationRe.MatchString(pathname) {
		if origin := r.Header.Get("X-WGSE-Origin"); origin != "" {
			upstreamHeaders.Set("X-WGSE-Origin", origin)
		}
	}
	if v1JobEventsRe.MatchString(pathname) {
		if lastID := r.Header.Get("Last-Event-ID"); lastEventIDRe.MatchString(lastID) {
			upstreamHeaders.Set("Last-Event-ID", lastID)
		}
	}
	if photoRead {
		for _, hdr := range []string{"If-None-Match", "If-Modified-Since"} {
			if v := r.Header.Get(hdr); v != "" && len(v) <= 256 {
				upstreamHeaders.Set(hdr, v)
			}
		}
	}

	rememberJobPaths := method == http.MethodGet && (pathname == "/v1/jobs" || v1JobRe.MatchString(pathname))
	s.forwardToUpstream(w, r, upstreamForwardSpec{
		method:              method,
		upstreamPath:        pathname,
		upstreamQuery:       upstreamQuery,
		headers:             upstreamHeaders,
		body:                bodyBytes,
		jobServerErrorShape: true,
		photoRead:           photoRead,
		allowLogTruncated:   v1JobLogRe.MatchString(pathname),
		useAdmissionGate:    usesJobAdmissionGate(method, pathname),
		rememberResultPaths: rememberJobPaths,
		workspace:           rerunOwner,
	})
}

func (s *Server) handleNextProxy(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if r.Method != http.MethodGet {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Message: "Method not allowed.", Code: "method_not_allowed"}, false)
		return
	}
	if !isRawPathClean(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "This route does not accept a request body.", Code: "bad_length"}, false)
		return
	}

	// Phase 3 native Go library route with desktop + redacted remote views (when configured).
	if s.handleNativeNextLibrary(w, r, info) {
		return
	}

	pathname := r.URL.Path
	trustedDesktop := info.desktopAuthenticated && auth.IsLocalDesktopRequest(r, info.listenPort)
	upstreamHeaders := make(http.Header)
	upstreamQuery := ""
	var upstreamPath string

	switch {
	case pathname == "/api/next/library":
		upstreamPath = "/v1/library"
	case pathname == "/api/next/jobs":
		upstreamPath = "/v1/jobs"
		upstreamQuery = "detail=1"
		if trustedDesktop {
			upstreamHeaders.Set("X-WGSE-Job-Inputs", "1")
		}
	case nextJobReadRe.MatchString(pathname):
		m := nextJobReadRe.FindStringSubmatch(pathname)
		upstreamPath = "/v1/jobs/" + m[1]
		if trustedDesktop {
			upstreamHeaders.Set("X-WGSE-Job-Inputs", "1")
			upstreamHeaders.Set("X-WGSE-Job-Invocation", "1")
		}
	case nextJobEventsRe.MatchString(pathname):
		m := nextJobEventsRe.FindStringSubmatch(pathname)
		upstreamPath = "/v1/jobs/" + m[1] + "/events"
		if lastID := r.Header.Get("Last-Event-ID"); lastEventIDRe.MatchString(lastID) {
			upstreamHeaders.Set("Last-Event-ID", lastID)
		}
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	s.forwardToUpstream(w, r, upstreamForwardSpec{
		method:              http.MethodGet,
		upstreamPath:        upstreamPath,
		upstreamQuery:       upstreamQuery,
		headers:             upstreamHeaders,
		jobServerErrorShape: false,
		rememberResultPaths: trustedDesktop && (pathname == "/api/next/jobs" || nextJobReadRe.MatchString(pathname)),
	})
}

type upstreamForwardSpec struct {
	method              string
	upstreamPath        string
	upstreamQuery       string
	headers             http.Header
	body                []byte
	jobServerErrorShape bool
	photoRead           bool
	allowLogTruncated   bool
	useAdmissionGate    bool
	attachmentFilename  string
	workspace           *workspaceLease // borrowed through response body close; caller releases
	rememberResultPaths bool
}

func (s *Server) forwardToUpstream(w http.ResponseWriter, r *http.Request, spec upstreamForwardSpec) {
	// Snapshot workspace state under RLock and RELEASE IMMEDIATELY before proxying.
	// This prevents long-lived SSE streams (/v1/jobs/{id}/events or /api/next/jobs/{id}/events)
	// from ever holding the workspace lock (#2648).
	var ws workspaceSnapshot
	if spec.workspace != nil {
		ws = spec.workspace.mustSnapshot()
		if !s.isCurrentWorkspace(ws.generation) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, spec.jobServerErrorShape)
			return
		}
	} else {
		owner := s.acquireRequestWorkspace(w, spec.jobServerErrorShape)
		if owner == nil {
			return
		}
		defer owner.Release()
		ws = owner.mustSnapshot()
	}
	if ws.upstream == nil || ws.upstreamToken == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Upstream job server unavailable.", Code: "upstream_unavailable"}, spec.jobServerErrorShape)
		return
	}

	// Tie the upstream request context to client disconnect, session revocation/expiry (via r.Context()),
	// AND workspace/server lifetime so any of them cancels upstream immediately with zero leaked goroutines.
	proxyCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	if spec.useAdmissionGate && ws.admissionGate != nil {
		select {
		case ws.admissionGate <- struct{}{}:
			defer func() { <-ws.admissionGate }()
		case <-proxyCtx.Done():
			return
		}
	}
	if spec.workspace != nil && !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The job server changed. Refresh and try again.", Code: "workspace_changed"}, spec.jobServerErrorShape)
		return
	}

	targetURL := url.URL{
		Scheme:   ws.upstream.Scheme,
		Host:     ws.upstream.Host,
		Path:     spec.upstreamPath,
		RawQuery: spec.upstreamQuery,
	}

	var bodyReader io.Reader
	if spec.body != nil {
		bodyReader = bytes.NewReader(spec.body)
	}
	upReq, err := http.NewRequestWithContext(proxyCtx, spec.method, targetURL.String(), bodyReader)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not construct upstream request.", Code: "upstream_proxy_error"}, spec.jobServerErrorShape)
		return
	}
	// Construct upstream headers strictly from the allow-list + daemon-held backend bearer.
	// Never copy client Authorization, Cookie, X-GFC-Token, Origin, Forwarded, X-Forwarded-*, or arbitrary X-WGSE-*.
	for name, vals := range spec.headers {
		for _, v := range vals {
			upReq.Header.Add(name, v)
		}
	}
	upReq.Header.Set("Authorization", "Bearer "+ws.upstreamToken)
	if spec.body != nil {
		upReq.ContentLength = int64(len(spec.body))
	}

	resp, err := s.upstreamClient.Do(upReq)
	if err != nil {
		if errors.Is(err, context.Canceled) || proxyCtx.Err() != nil {
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Upstream proxy error.", Code: "upstream_proxy_error"}, spec.jobServerErrorShape)
		return
	}
	defer resp.Body.Close()

	status := resp.StatusCode
	if status >= 300 && status < 400 && !(spec.photoRead && status == http.StatusNotModified) {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Upstream redirect rejected.", Code: "upstream_proxy_error"}, spec.jobServerErrorShape)
		return
	}

	if spec.photoRead {
		if ws.nativeLibrary != nil && (spec.method == http.MethodPost || spec.method == http.MethodDelete) && status >= 200 && status < 300 {
			ws.nativeLibrary.Invalidate()
		}
		s.writePhotoProxyResponse(w, spec.method, resp, spec.jobServerErrorShape)
		return
	}

	if ws.nativeLibrary != nil && (spec.method == http.MethodPost || spec.method == http.MethodDelete) &&
		strings.HasPrefix(spec.upstreamPath, "/v1/library/") && status >= 200 && status < 300 {
		ws.nativeLibrary.Invalidate()
	}

	contentType := normalizeMediaType(resp.Header.Get("Content-Type"))
	if _, ok := allowedUpstreamResponseTypes[contentType]; !ok {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Unexpected upstream content type.", Code: "upstream_proxy_error"}, spec.jobServerErrorShape)
		return
	}

	// Emit ONLY safe response headers; never pass through Set-Cookie, Location, CORS, or credentials.
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Cache-Control", "no-store")
	if spec.allowLogTruncated {
		if truncated := resp.Header.Get("X-WGSE-Log-Truncated"); truncated != "" {
			w.Header().Set("X-WGSE-Log-Truncated", truncated)
		}
	}
	if spec.attachmentFilename != "" && status >= 200 && status < 300 {
		w.Header().Set("Content-Disposition", `attachment; filename="`+spec.attachmentFilename+`"`)
	}
	w.WriteHeader(status)

	if contentType == "text/event-stream" {
		flusher, _ := w.(http.Flusher)
		if flusher != nil {
			flusher.Flush()
		}
		buf := make([]byte, 4096)
		for {
			n, rerr := resp.Body.Read(buf)
			if n > 0 {
				if _, werr := w.Write(buf[:n]); werr != nil {
					return
				}
				if flusher != nil {
					flusher.Flush()
				}
			}
			if rerr != nil {
				return
			}
		}
	}

	if spec.rememberResultPaths && status == http.StatusOK && contentType == "application/json" {
		data, rerr := io.ReadAll(io.LimitReader(resp.Body, maxUpstreamJSONBytes+1))
		if rerr == nil && int64(len(data)) <= maxUpstreamJSONBytes {
			s.rememberTrustedJobResultJSON(data)
		}
		_, _ = w.Write(data)
		if int64(len(data)) > maxUpstreamJSONBytes {
			_, _ = io.Copy(w, resp.Body)
		}
		return
	}

	_, _ = io.Copy(w, resp.Body)
}

func (s *Server) writePhotoProxyResponse(w http.ResponseWriter, method string, resp *http.Response, jobServerErrorShape bool) {
	status := resp.StatusCode
	w.Header().Set("Cache-Control", "private, no-cache")
	for _, hdr := range []string{"ETag", "Last-Modified"} {
		if v := resp.Header.Get(hdr); v != "" {
			w.Header().Set(hdr, v)
		}
	}
	if status == http.StatusNotModified {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		w.WriteHeader(http.StatusNotModified)
		return
	}
	contentType := normalizeMediaType(resp.Header.Get("Content-Type"))
	var allowed bool
	if status == http.StatusOK {
		_, allowed = allowedProxyPhotoTypes[contentType]
	} else {
		allowed = contentType == "application/json"
	}
	if !allowed {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Unexpected upstream photo content type.", Code: "upstream_proxy_error"}, jobServerErrorShape)
		return
	}
	if cl := resp.Header.Get("Content-Length"); cl != "" {
		w.Header().Set("Content-Length", cl)
	}
	w.Header().Set("Content-Type", contentType)
	if status != http.StatusOK {
		w.Header().Set("Cache-Control", "no-store")
	}
	w.WriteHeader(status)
	if method == http.MethodHead {
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4<<10))
		return
	}
	_, _ = io.Copy(w, resp.Body)
}

type pathPickRequest struct {
	Kind        string          `json:"kind"`
	Title       string          `json:"title,omitempty"`
	DefaultPath string          `json:"defaultPath,omitempty"`
	Filename    string          `json:"filename,omitempty"`
	Multiple    bool            `json:"multiple,omitempty"`
	ManualOnly  bool            `json:"manualOnly,omitempty"`
	NewRoot     bool            `json:"newRoot,omitempty"`
	Selection   json.RawMessage `json:"selection,omitempty"`
}

const bundlePickerSelectionMessage = "Select a bundle folder or manifest.json. Extract bundle archives first."

func isPickedBundleFile(p string) bool {
	return filepath.Base(p) == "manifest.json"
}

func (s *Server) handleBrowserPathPickSelection(
	w http.ResponseWriter,
	r *http.Request,
	kind string,
	reqBody pathPickRequest,
) {
	trimmed := bytes.TrimSpace(reqBody.Selection)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection.", Code: "usage"}, false)
		return
	}

	var rawItems []json.RawMessage
	if trimmed[0] == '[' {
		if err := json.Unmarshal(trimmed, &rawItems); err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection.", Code: "usage"}, false)
			return
		}
	} else {
		rawItems = []json.RawMessage{trimmed}
	}
	if len(rawItems) == 0 || len(rawItems) > 100 || (len(rawItems) > 1 && (kind != "file" || !reqBody.Multiple)) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid number of picker selections.", Code: "usage"}, false)
		return
	}

	var allowedRoots []string
	if !reqBody.ManualOnly && !(reqBody.NewRoot && kind == "directory") {
		owner := s.acquireRequestWorkspace(w, false)
		if owner == nil {
			return
		}
		defer owner.Release()
		ws := owner.mustSnapshot()
		if ws.nativeLibrary != nil {
			for _, raw := range ws.nativeLibrary.BrowseRoots() {
				if raw == "" {
					continue
				}
				if abs, err := filepath.Abs(raw); err == nil && isLocalAbsolutePath(abs) {
					allowedRoots = append(allowedRoots, filepath.Clean(abs))
				}
			}
		}
		if len(allowedRoots) == 0 {
			roots, herr := s.allowedPathsWithSnapshot(r.Context(), ws)
			if herr != nil {
				writeHTTPError(w, herr, false)
				return
			}
			allowedRoots = roots
		}

	}

	resolvedPaths := make([]string, 0, len(rawItems))
	for _, item := range rawItems {
		item = bytes.TrimSpace(item)
		if len(item) == 0 {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection.", Code: "usage"}, false)
			return
		}
		if reqBody.ManualOnly || (reqBody.NewRoot && kind == "directory") {
			var typed string
			if err := json.Unmarshal(item, &typed); err != nil || strings.TrimSpace(typed) == "" || !isLocalAbsolutePath(typed) {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Enter an absolute local path.", Code: "usage"}, false)
				return
			}
			resolvedPaths = append(resolvedPaths, filepath.Clean(typed))
			continue
		}
		var loc struct {
			Root string `json:"root"`
			Path string `json:"path"`
		}
		if err := json.Unmarshal(item, &loc); err != nil || loc.Root == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection.", Code: "usage"}, false)
			return
		}
		abs, ok := resolveBrowsePathFromRoots(allowedRoots, loc.Root, loc.Path)
		if !ok {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Selected path is outside allowed folders.", Code: "forbidden"}, false)
			return
		}
		resolvedPaths = append(resolvedPaths, abs)
	}

	selected := strings.Join(resolvedPaths, "\n")
	if kind == "bundle" && !isPickedBundleFile(selected) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: bundlePickerSelectionMessage, Code: "usage"}, false)
		return
	}
	if kind == "bundle" {
		s.RememberPickedBundle(selected)
	}
	resp := map[string]any{
		"kind":      kind,
		"path":      selected,
		"cancelled": false,
	}
	if reqBody.Multiple {
		resp["paths"] = resolvedPaths
	}
	if reqBody.NewRoot && kind == "directory" {
		if canon, err := filepath.EvalSymlinks(selected); err == nil && canon != "" {
			resp["canonicalPath"] = canon
		} else {
			resp["canonicalPath"] = selected
		}
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handlePathPick(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}

	var reqBody pathPickRequest
	if herr := decodeJSONBody(r, 64<<10, &reqBody); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	kind := reqBody.Kind
	if kind == "" {
		kind = "file"
	}
	switch kind {
	case "file", "directory", "folder", "save", "bundle":
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid path picker kind.", Code: "invalid_picker_kind"}, false)
		return
	}

	if s.cfg.NativePickerPort <= 0 {
		normalizedKind := kind
		if normalizedKind == "folder" {
			normalizedKind = "directory"
		}
		if len(bytes.TrimSpace(reqBody.Selection)) > 0 {
			s.handleBrowserPathPickSelection(w, r, normalizedKind, reqBody)
			return
		}
		pickerMode := "browse"
		if reqBody.ManualOnly || (reqBody.NewRoot && normalizedKind == "directory") {
			pickerMode = "manual"
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"kind":   normalizedKind,
			"picker": pickerMode,
		})
		return
	}

	q := url.Values{}
	q.Set("kind", kind)
	if reqBody.Title != "" {
		q.Set("title", reqBody.Title)
	}
	if reqBody.DefaultPath != "" {
		q.Set("defaultPath", reqBody.DefaultPath)
	}
	if reqBody.Filename != "" {
		q.Set("filename", reqBody.Filename)
	}
	if reqBody.Multiple {
		q.Set("multiple", "true")
	}

	pickerURL := fmt.Sprintf("http://127.0.0.1:%d/pick?%s", s.cfg.NativePickerPort, q.Encode())
	upReq, err := http.NewRequestWithContext(r.Context(), http.MethodGet, pickerURL, nil)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Failed to construct picker request."}, false)
		return
	}
	upReq.Header.Set(auth.APITokenHeader, s.cfg.APIToken)

	resp, err := s.pickerClient.Do(upReq)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Native picker unavailable.", Code: "picker_unavailable"}, false)
		return
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Failed to read picker response."}, false)
		return
	}
	if resp.StatusCode == http.StatusOK && (kind == "directory" || kind == "folder" || kind == "bundle") {
		var picked map[string]any
		if json.Unmarshal(body, &picked) == nil && picked != nil {
			cancelled, _ := picked["cancelled"].(bool)
			pickedPath, _ := picked["path"].(string)
			if !cancelled && pickedPath != "" {
				if kind == "bundle" && !isBundleFileOrDir(pickedPath) {
					writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: bundlePickerSelectionMessage}, false)
					return
				}
				if kind == "directory" || kind == "folder" || isBundleFileOrDir(pickedPath) {
					s.RememberPickedBundle(pickedPath)
				}
				if reqBody.NewRoot && (kind == "directory" || kind == "folder") {
					if canon, err := filepath.EvalSymlinks(pickedPath); err == nil && canon != "" {
						picked["canonicalPath"] = canon
					} else {
						picked["canonicalPath"] = filepath.Clean(pickedPath)
					}
					if enriched, err := json.Marshal(picked); err == nil {
						body = enriched
					}
				}
			}
		}
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store, max-age=0")
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(body)
}

func (s *Server) handleShutdown(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(r.Body, 4<<10))
	w.Header().Set("Connection", "close")
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	if flusher, ok := w.(http.Flusher); ok {
		flusher.Flush()
	}
	if s.cfg.OnShutdown != nil {
		go s.cfg.OnShutdown()
	}
}
