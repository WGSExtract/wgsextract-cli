package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	toml "github.com/pelletier/go-toml/v2"
)

var automaticOriginOps = map[string]struct{}{
	"data/status":           {},
	"data/list":             {},
	"library/examples/list": {},
	"ref/status":            {},
	"ref/list":              {},
	"tools/list":            {},
}

func isAutomaticOriginOp(op string, params map[string]any) bool {
	if denseSA, _ := params["dense_sa"].(bool); denseSA {
		return false // Someone asked for a FASTA's dense suffix-array files.
	}
	_, auto := automaticOriginOps[op]
	return auto
}

var allowedOriginSurfaces = map[string]struct{}{
	"tools":      {},
	"person":     {},
	"library":    {},
	"guided":     {},
	"references": {},
	"batch":      {},
}

var configuredDataRootKeys = []struct {
	key            string
	underWorkspace bool
	underConfigDir bool
}{
	{key: "mygenomes_library", underWorkspace: true},
	{key: "reference_library", underConfigDir: true},
	{key: "reference_genome_library", underConfigDir: true},
	{key: "output_directory"},
}

func expandLeadingTilde(raw string) string {
	if raw == "~" || strings.HasPrefix(raw, "~/") || strings.HasPrefix(raw, `~\`) {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			if raw == "~" {
				return home
			}
			return filepath.Join(home, raw[2:])
		}
	}
	return raw
}

func isUncreatedChildOf(root, parent string) bool {
	if parent == "" || !filepath.IsAbs(root) {
		return false
	}
	realParent, err := filepath.EvalSymlinks(parent)
	if err != nil {
		return false
	}
	cleanRoot := filepath.Clean(root)
	cleanParent := filepath.Clean(realParent)
	if cleanRoot == cleanParent {
		return false
	}
	rel, err := filepath.Rel(cleanParent, cleanRoot)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return false
	}
	_, statErr := os.Stat(cleanRoot)
	return os.IsNotExist(statErr)
}

// ConfiguredDataRootsFromDoc returns validated non-browsable data roots from
// an effective merged config document (mygenomes_library, reference_library,
// reference_genome_library, output_directory), matching commands/serve.py:_configured_roots().
func ConfiguredDataRootsFromDoc(doc map[string]any, configDir, workspaceDir string) []string {
	if len(doc) == 0 {
		return nil
	}
	norm := normalizeConfigAliases(doc)
	var out []string
	seen := make(map[string]struct{})
	for _, spec := range configuredDataRootKeys {
		v, ok := norm[spec.key].(string)
		if !ok {
			continue
		}
		v = strings.TrimSpace(v)
		if v == "" {
			continue
		}
		expanded := filepath.Clean(expandLeadingTilde(v))
		if err := jobs.ValidateAllowedRoots([]string{expanded}); err != nil {
			continue
		}
		info, statErr := os.Stat(expanded)
		okDir := statErr == nil && info.IsDir()
		if !okDir && spec.underWorkspace && workspaceDir != "" {
			okDir = isUncreatedChildOf(expanded, workspaceDir)
		}
		if !okDir && spec.underConfigDir && configDir != "" {
			okDir = isUncreatedChildOf(expanded, configDir)
		}
		if !okDir {
			continue
		}
		if _, dup := seen[expanded]; dup {
			continue
		}
		seen[expanded] = struct{}{}
		out = append(out, expanded)
	}
	return out
}

// ConfiguredDataRootsFromConfig returns validated non-browsable data roots from
// a single config.toml file.
func ConfiguredDataRootsFromConfig(configPath, workspaceDir string) []string {
	configPath = strings.TrimSpace(configPath)
	if configPath == "" {
		return nil
	}
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return nil
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return nil
	}
	return ConfiguredDataRootsFromDoc(doc, filepath.Dir(configPath), workspaceDir)
}

// MergeAllowedRoots returns base plus any deduplicated extra roots while
// preserving nil vs non-nil empty base semantics.
func MergeAllowedRoots(base, extra []string) []string {
	if base == nil && len(extra) == 0 {
		return nil
	}
	out := make([]string, 0, len(base)+len(extra))
	seen := make(map[string]struct{}, len(base)+len(extra))
	for _, r := range base {
		clean := filepath.Clean(r)
		if _, dup := seen[clean]; dup {
			continue
		}
		seen[clean] = struct{}{}
		out = append(out, r)
	}
	for _, r := range extra {
		clean := filepath.Clean(r)
		if _, dup := seen[clean]; dup {
			continue
		}
		seen[clean] = struct{}{}
		out = append(out, r)
	}
	return out
}

func (s *Server) mergeConfiguredDataRoots(roots []string) []string {
	if s.cfg.CLIOnly {
		return roots
	}
	cfgPath := s.activeConfigFilePath()
	if cfgPath == "" {
		return roots
	}
	target := cfgPath
	if resolved, err := auth.RealPathAllowingMissing(cfgPath); err == nil {
		target = resolved
	}
	doc, err := s.readEffectiveConfigTOMLDoc(target)
	if err != nil || len(doc) == 0 {
		return roots
	}
	extra := ConfiguredDataRootsFromDoc(doc, filepath.Dir(target), s.activeWorkspaceDir())
	if len(extra) == 0 {
		return roots
	}
	return MergeAllowedRoots(roots, extra)
}

func cloneAllowedRoots(src []string) []string {
	if src == nil {
		return nil
	}
	out := make([]string, len(src))
	copy(out, src)
	return out
}

func (s *Server) effectiveBaseAllowedRootsFor(ws workspaceSnapshot, mgr *jobs.Manager) []string {
	s.restartStateMu.RLock()
	hasDyn := s.hasDynamicBaseAllowed
	var dynCopy []string
	if hasDyn {
		dynCopy = cloneAllowedRoots(s.dynamicBaseAllowed)
	}
	s.restartStateMu.RUnlock()
	if hasDyn {
		return dynCopy
	}
	switch {
	case ws.nativeLibrary != nil:
		roots := ws.nativeLibrary.AllowedRoots()
		if roots == nil {
			return []string{}
		}
		return cloneAllowedRoots(roots)
	case mgr != nil && mgr == s.mcpManager && s.hasBaseMCPAllowed:
		return cloneAllowedRoots(s.baseMCPAllowed)
	case s.hasBaseNativeAllowed:
		return cloneAllowedRoots(s.baseNativeAllowed)
	case s.hasBaseMCPAllowed:
		return cloneAllowedRoots(s.baseMCPAllowed)
	case s.cfg.PreflightAllowed != nil:
		return cloneAllowedRoots(s.cfg.PreflightAllowed)
	case mgr != nil:
		return cloneAllowedRoots(mgr.Allowed())
	default:
		return nil
	}
}

func (s *Server) effectiveNativeAllowedRoots(ws workspaceSnapshot) []string {
	return s.mergeConfiguredDataRoots(s.effectiveBaseAllowedRootsFor(ws, ws.nativeJobs))
}

func (s *Server) effectiveMCPAllowedRoots(ws workspaceSnapshot) []string {
	return s.mergeConfiguredDataRoots(s.effectiveBaseAllowedRootsFor(ws, s.mcpManager))
}

func (s *Server) buildPreflightContext(mgr *jobs.Manager, local bool) jobs.PreflightContext {
	ws := workspaceSnapshot{nativeJobs: mgr, nativeLibrary: s.currentNativeLibrary()}
	return s.buildPreflightContextForWorkspace(ws, local)
}

func (s *Server) buildPreflightContextForWorkspace(ws workspaceSnapshot, local bool) jobs.PreflightContext {
	var pctx jobs.PreflightContext
	if ws.nativeJobs != nil {
		pctx = ws.nativeJobs.PreflightContext(s.cfg.AllowDestructive, s.cfg.AllowReferenceRemoval)
	}
	pctx.Allowed = s.effectiveNativeAllowedRoots(ws)
	if pctx.ConfigPath == "" && s.cfg.ExplicitConfigFile {
		pctx.ConfigPath = s.activeConfigFilePath()
	} else if !s.cfg.ExplicitConfigFile && pctx.ConfigPath == "" && pctx.WorkspaceDir == "" {
		pctx.WorkspaceDir = s.activeWorkspaceDir()
	}
	if ws.nativeLibrary != nil {
		if ws.nativeLibrary.RegistryPath() != "" {
			pctx.VariantVerdictsPath = filepath.Join(filepath.Dir(ws.nativeLibrary.RegistryPath()), "library-variant-facts.json")
		}
		if mgRoot := ws.nativeLibrary.MyGenomesRoot(); mgRoot != "" {
			pctx.CatalogRoot = mgRoot
		}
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

var nextWorkingCopyRe = regexp.MustCompile(`^/api/next/working-copies/[a-f0-9]{64}$`)

// handleNativeNextWorkingCopies serves GET /api/next/working-copies and
// DELETE /api/next/working-copies/{id} directly from the native preflight evaluator
// for authenticated local desktop requests.
func (s *Server) handleNativeNextWorkingCopies(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	if hasRequestBody(r) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, false)
		return
	}
	if r.URL.RawQuery != "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "Working copies do not accept query parameters."}, false)
		return
	}
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	qe, ok := s.preflight.(jobs.ServerQueryEvaluator)
	if !ok || ws.nativeJobs == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "upstream_unavailable", Message: "Working copy service is unavailable."}, false)
		return
	}
	pctx := s.buildPreflightContextForWorkspace(ws, true)
	switch {
	case r.URL.Path == "/api/next/working-copies" && r.Method == http.MethodGet:
		res, err := qe.ListWorkingCopies(r.Context(), pctx)
		if err != nil {
			writeJobsError(w, err, false)
			return
		}
		writeJSON(w, http.StatusOK, res)
	case nextWorkingCopyRe.MatchString(r.URL.Path) && r.Method == http.MethodDelete:
		key := strings.TrimPrefix(r.URL.Path, "/api/next/working-copies/")
		res, err := qe.RemoveWorkingCopy(r.Context(), key, pctx)
		if err != nil {
			writeJobsError(w, err, false)
			return
		}
		writeJSON(w, http.StatusOK, res)
	default:
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusMethodNotAllowed, Code: "method_not_allowed", Message: "Method not allowed."}, false)
	}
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
	owner := s.acquireRequestWorkspace(w, true)
	if owner == nil {
		return true
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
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
		writeJSON(w, http.StatusOK, Operations{Ops: summaries})
		return true

	case pathname == "/v1/openapi.json" && method == http.MethodGet:
		if hasRequestBody(r) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "bad_length", Message: "This route does not accept a request body."}, true)
			return true
		}
		if r.URL.RawQuery != "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Code: "usage", Message: "This route does not accept query parameters."}, true)
			return true
		}
		py := jobs.UnwrapPythonPreflight(preflight)
		if py == nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Code: "not_found", Message: "Not found."}, true)
			return true
		}
		doc, err := py.OpenAPI(r.Context())
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
		writeJSON(w, http.StatusOK, doc)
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
		pctx := s.buildPreflightContextForWorkspace(ws, true)
		caps, err := qe.Capabilities(r.Context(), pctx)
		if err != nil {
			writeJobsError(w, err, true)
			return true
		}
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

	case (pathname == "/v1/data/downloads" || pathname == "/v1/ref/downloads") && method == http.MethodPost:
		if ws.upstream != nil {
			return false
		}
		s.handleNativeV1Downloads(w, r, ws, mgr, preflight)
		return true

	case pathname == "/v1/jobs/analysis-batch" && method == http.MethodPost:
		if ws.upstream != nil {
			return false
		}
		s.handleNativeAnalysisBatch(w, r, ws, mgr, preflight, true)
		return true

	case v1AlternateOutputRe.MatchString(pathname) && method == http.MethodPost:
		if ws.upstream != nil {
			return false
		}
		m := v1AlternateOutputRe.FindStringSubmatch(pathname)
		s.handleNativeAlternateOutput(w, r, ws, mgr, preflight, m[1], true)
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
	checkDeps := !s.cfg.CLIOnly
	if q.Has("check_dependencies") {
		checkDeps = queryFlag(r, "check_dependencies")
	}
	callerChecks := q.Get("caller_checks") == "1"

	if len(r.Header.Values("X-WGSE-Job-ID")) > 1 || len(r.Header.Values("X-WGSE-Origin")) > 1 {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "bad_headers",
			Message: "Duplicate request headers are refused.",
		}, true)
		return
	}
	var estJobID string
	if vals := r.Header.Values("X-WGSE-Job-ID"); len(vals) == 1 && vals[0] != "" {
		if err := jobs.RequireUUIDv4(vals[0]); err != nil {
			writeJobsError(w, err, true)
			return
		}
		estJobID = vals[0]
	}
	estOrigin, err := parseSubmittedOrigin(r.Header.Get("X-WGSE-Origin"), true, opName, offlineParams)
	if err != nil {
		writeJobsError(w, err, true)
		return
	}
	if estJobID == "" && jobs.NeedsPreGeneratedJobID(opName, estOrigin) {
		genID, gerr := jobs.GenerateUUIDv4()
		if gerr != nil {
			writeJobsError(w, gerr, true)
			return
		}
		estJobID = genID
	}

	pctx := s.buildPreflightContextForWorkspace(ws, true)
	if opName == "vcf/index" && ws.nativeLibrary != nil && ws.nativeJobs != nil {
		input, _ := offlineParams["vcf_input"].(string)
		if input == "" {
			input, _ = offlineParams["input"].(string)
		}
		pctx.SortedVCFStamps = ws.nativeLibrary.SortedVCFStamps(r.Context(), input, pctx.Allowed, library.SnapshotOptions{
			IncludeUnlisted: true,
			JobEpoch:        ws.nativeJobs.FinishedGeneration(),
			LineageLookup:   s.libraryLineageLookup(ws),
		})
	}
	est, err := preflight.Estimate(r.Context(), jobs.EstimateRequest{
		Op:                opName,
		Params:            offlineParams,
		JobID:             estJobID,
		Origin:            estOrigin,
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

	origin, err := parseSubmittedOrigin(r.Header.Get("X-WGSE-Origin"), true, opName, params)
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

	if jobID == "" && jobs.NeedsPreGeneratedJobID(opName, origin) {
		genID, gerr := jobs.GenerateUUIDv4()
		if gerr != nil {
			writeJobsError(w, gerr, true)
			return
		}
		jobID = genID
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	pctx := s.buildPreflightContextForWorkspace(ws, true)
	sub, err := preflight.PrepareSubmission(callCtx, jobs.PrepareRequest{
		Op:               opName,
		Params:           params,
		JobID:            jobID,
		Origin:           origin,
		AllowOnlineOnly:  allowOnlineOnly,
		OnlineOnlyDigest: onlineOnlyDigest,
		Context:          pctx,
	})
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

	var checkRemoveSource func(paths []string) error
	if sub.Op == jobs.RemoveSourceOp {
		if ws.nativeLibrary == nil {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusServiceUnavailable,
				Code:    "library_unavailable",
				Message: "Could not verify library protection for source removal.",
			}, true)
			return
		}
		lib := ws.nativeLibrary
		reqCtx := r.Context()
		checkRemoveSource = func(paths []string) error {
			// Submit has reserved the removal but hasn't admitted it. Import
			// checks the workspace under scanMu, so don't hold a workspace
			// reader while waiting for that lock: a queued writer blocks import.
			s.workspaceMu.RUnlock()
			err := lib.CheckPathsNotLabProtected(reqCtx, paths)
			s.workspaceMu.RLock()
			if s.workspace.generation != ws.generation {
				return &jobs.RequestError{
					Status:  http.StatusConflict,
					Code:    "workspace_changed",
					Message: "The job server changed. Refresh and try again.",
				}
			}
			if err == nil {
				return nil
			}
			if ae, ok := library.AsAPIError(err); ok {
				return &jobs.RequestError{
					Status:  ae.Status,
					Code:    ae.Code,
					Message: ae.Message,
				}
			}
			return &jobs.RequestError{
				Status:  http.StatusInternalServerError,
				Code:    "internal",
				Message: "Could not verify library protection for source removal.",
			}
		}
	}

	if s.onBeforeNativeSubmit != nil {
		s.onBeforeNativeSubmit()
	}
	// Pin the generation through admission (workspaceMu -> mgr.mu). Only
	// checkRemoveSource drops the pin and revalidates before Submit can proceed.
	s.workspaceMu.RLock()
	if s.workspace.generation != ws.generation {
		s.workspaceMu.RUnlock()
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, true)
		return
	}
	leaseTransferred = true
	snap, err := mgr.Submit(jobs.SubmitRequest{
		ID:                   jobID,
		Op:                   sub.Op,
		Kind:                 sub.Kind,
		Params:               sub.Params,
		WriteFolders:         sub.WriteFolders,
		IsolatedOutdir:       sub.IsolatedOutdir,
		Card:                 card,
		ApprovedDownloadPlan: sub.ApprovedDownloadPlan,
		ApprovedOnlineOnly:   approvedOnlineOnly,
		ConversionEvidence:   sub.ConversionEvidence,
		CheckRemoveSource:    checkRemoveSource,
		Origin:               origin,
		HeldWorkspaceLease:   wsLease,
	})
	s.workspaceMu.RUnlock()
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

func (s *Server) handleAnalysisBatchRoute(w http.ResponseWriter, r *http.Request, info requestAuthInfo, jobServerErrorShape bool) {
	local := auth.IsLocalDesktopRequest(r, info.listenPort) && info.desktopAuthenticated
	if !local {
		code := "desktop_only"
		msg := "Analysis batches are only available on this computer."
		if jobServerErrorShape {
			code = "bad_host"
			msg = "The desktop job bridge is only available on loopback."
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: code, Message: msg}, jobServerErrorShape)
		return
	}

	owner := s.acquireRequestWorkspace(w, jobServerErrorShape)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.upstream != nil && ws.upstreamToken != "" {
		raw, herr := s.readBoundedJSONBody(r)
		if herr != nil {
			writeHTTPError(w, herr, jobServerErrorShape)
			return
		}
		bodyObj, herr := parseJSONObjectPreserveNumbers(raw)
		if herr != nil {
			writeHTTPError(w, herr, jobServerErrorShape)
			return
		}
		encoded, err := json.Marshal(bodyObj)
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode request body."}, jobServerErrorShape)
			return
		}
		headers := make(http.Header)
		headers.Set("Content-Type", "application/json")
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodPost,
			upstreamPath:        "/v1/jobs/analysis-batch",
			upstreamQuery:       r.URL.RawQuery,
			headers:             headers,
			body:                encoded,
			jobServerErrorShape: jobServerErrorShape,
			useAdmissionGate:    true,
			workspace:           owner,
		})
		return
	}
	if ws.nativeJobs == nil || s.preflight == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "upstream_unavailable", Message: "Job server unavailable."}, jobServerErrorShape)
		return
	}
	s.handleNativeAnalysisBatch(w, r, ws, ws.nativeJobs, s.preflight, jobServerErrorShape)
}

func (s *Server) handleNativeAnalysisBatch(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	mgr *jobs.Manager,
	preflight jobs.PreflightEvaluator,
	jobServerErrorShape bool,
) {
	q := r.URL.Query()
	for k := range q {
		if k != "allow_online_only" && k != "online_only_digest" {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Code:    "usage",
				Message: "Choose an analysis and 1–128 distinct jobs.",
			}, jobServerErrorShape)
			return
		}
	}
	allowOnlineOnly := queryFlag(r, "allow_online_only")
	onlineOnlyDigest := q.Get("online_only_digest")
	if q.Has("online_only_digest") && (!allowOnlineOnly || !sha256LowerHexRe.MatchString(onlineOnlyDigest)) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "Choose an analysis and 1–128 distinct jobs.",
		}, jobServerErrorShape)
		return
	}

	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	// Strictly allow ONLY {"op", "jobs"} or {"jobs"} — never accept allow_network or arbitrary flags.
	validKeys := false
	if _, hasJobs := body["jobs"]; hasJobs {
		if len(body) == 1 {
			validKeys = true
		} else if len(body) == 2 {
			_, hasOp := body["op"]
			validKeys = hasOp
		}
	}
	if !validKeys {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "Choose an analysis and 1–128 distinct jobs.",
		}, jobServerErrorShape)
		return
	}

	wf, ok := preflight.(jobs.JobWorkflowEvaluator)
	if !ok || wf == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Code:    "upstream_unavailable",
			Message: "Analysis batch preflight is unavailable.",
		}, jobServerErrorShape)
		return
	}

	// Serialize admission per workspace generation, matching single-job submission.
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
		}, jobServerErrorShape)
		return
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	// Analysis batches are strictly offline; never inherit or forward network permissions.
	pctx := s.buildPreflightContextForWorkspace(ws, true)
	pctx.Network = "off"
	pctx.AllowLargeDownload = false

	batch, err := wf.PrepareAnalysisBatch(callCtx, body, allowOnlineOnly, onlineOnlyDigest, pctx)
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, jobServerErrorShape)
		return
	}
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	memberApprovedOnlineOnly, err := jobs.ValidateBatchAdmission(batch, pctx, allowOnlineOnly, onlineOnlyDigest)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	total := len(batch.Members)
	submitReqs := make([]jobs.SubmitRequest, total)
	for i, member := range batch.Members {
		pos := i + 1
		tot := total
		kind := member.Kind
		if kind == "" {
			kind = jobs.KindJob
		}
		submitReqs[i] = jobs.SubmitRequest{
			ID:                 member.ID,
			Op:                 member.Op,
			Kind:               kind,
			Params:             member.Params,
			WriteFolders:       member.WriteFolders,
			BatchMember:        true,
			IsolatedOutdir:     member.IsolatedOutdir,
			ApprovedOnlineOnly: memberApprovedOnlineOnly[i],
			Origin: &jobs.JobOrigin{
				Surface:  "batch",
				Position: &pos,
				Total:    &tot,
			},
		}
	}

	s.workspaceMu.RLock()
	if s.workspace.generation != ws.generation {
		s.workspaceMu.RUnlock()
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, jobServerErrorShape)
		return
	}
	ids, err := mgr.SubmitBatch(submitReqs)
	s.workspaceMu.RUnlock()
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}
	writeJSON(w, http.StatusAccepted, map[string]any{"ids": ids})
}

func (s *Server) handleAlternateOutputRoute(w http.ResponseWriter, r *http.Request, info requestAuthInfo, origJobID string, jobServerErrorShape bool) {
	local := auth.IsLocalDesktopRequest(r, info.listenPort) && info.desktopAuthenticated
	if !local {
		code := "desktop_only"
		msg := "Job output actions are only available on this computer."
		if jobServerErrorShape {
			code = "bad_host"
			msg = "The desktop job bridge is only available on loopback."
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Code: code, Message: msg}, jobServerErrorShape)
		return
	}
	owner := s.acquireRequestWorkspace(w, jobServerErrorShape)
	if owner == nil {
		return
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.upstream != nil && ws.upstreamToken != "" {
		raw, herr := s.readBoundedJSONBody(r)
		if herr != nil {
			writeHTTPError(w, herr, jobServerErrorShape)
			return
		}
		bodyObj, herr := parseJSONObjectPreserveNumbers(raw)
		if herr != nil {
			writeHTTPError(w, herr, jobServerErrorShape)
			return
		}
		encoded, err := json.Marshal(bodyObj)
		if err != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not encode request body."}, jobServerErrorShape)
			return
		}
		headers := make(http.Header)
		headers.Set("Content-Type", "application/json")
		if jobID := r.Header.Get("X-WGSE-Job-ID"); jobID != "" {
			headers.Set("X-WGSE-Job-ID", jobID)
		}
		s.forwardToUpstream(w, r, upstreamForwardSpec{
			method:              http.MethodPost,
			upstreamPath:        "/v1/jobs/" + origJobID + "/alternate-output",
			upstreamQuery:       r.URL.RawQuery,
			headers:             headers,
			body:                encoded,
			jobServerErrorShape: jobServerErrorShape,
			useAdmissionGate:    true,
			workspace:           owner,
		})
		return
	}
	if ws.nativeJobs == nil || s.preflight == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "upstream_unavailable", Message: "Job server unavailable."}, jobServerErrorShape)
		return
	}
	s.handleNativeAlternateOutput(w, r, ws, ws.nativeJobs, s.preflight, origJobID, jobServerErrorShape)
}

func (s *Server) handleNativeAlternateOutput(
	w http.ResponseWriter,
	r *http.Request,
	ws workspaceSnapshot,
	mgr *jobs.Manager,
	preflight jobs.PreflightEvaluator,
	origJobID string,
	jobServerErrorShape bool,
) {
	if len(r.Header.Values("X-WGSE-Job-ID")) > 1 {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "bad_headers",
			Message: "Duplicate request headers are refused.",
		}, jobServerErrorShape)
		return
	}
	rawQuery := r.URL.RawQuery
	if rawQuery != "" && rawQuery != "check=1" && !altOutputQueryRe.MatchString(rawQuery) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "Alternate output only accepts the preflight or online-only approval.",
		}, jobServerErrorShape)
		return
	}
	check := rawQuery == "check=1"
	allowOnlineOnly := queryFlag(r, "allow_online_only")
	onlineOnlyDigest := r.URL.Query().Get("online_only_digest")

	raw, herr := s.readBoundedJSONBody(r)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	body, herr := parseJSONObjectPreserveNumbers(raw)
	if herr != nil {
		writeHTTPError(w, herr, jobServerErrorShape)
		return
	}
	outdir, okOut := body["outdir"].(string)
	if len(body) != 1 || !okOut || outdir == "" {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusBadRequest,
			Code:    "usage",
			Message: "Expected an object with an output folder.",
		}, jobServerErrorShape)
		return
	}

	var newJobID string
	if !check {
		vals := r.Header.Values("X-WGSE-Job-ID")
		if len(vals) != 1 || vals[0] == "" {
			writeHTTPError(w, &auth.HTTPError{
				Status:  http.StatusBadRequest,
				Code:    "invalid_job_id",
				Message: "Supply X-WGSE-Job-ID for the new attempt.",
			}, jobServerErrorShape)
			return
		}
		if err := jobs.RequireUUIDv4(vals[0]); err != nil {
			writeJobsError(w, err, jobServerErrorShape)
			return
		}
		newJobID = vals[0]
	}

	wf, ok := preflight.(jobs.JobWorkflowEvaluator)
	if !ok || wf == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Code:    "upstream_unavailable",
			Message: "Alternate output preflight is unavailable.",
		}, jobServerErrorShape)
		return
	}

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
		}, jobServerErrorShape)
		return
	}

	origSnap, err := mgr.Get(origJobID)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	callCtx, cancel := context.WithCancel(r.Context())
	defer cancel()
	stopWatch := context.AfterFunc(ws.ctx, cancel)
	defer stopWatch()

	// Alternate output attempts are strictly offline; never carry forward old network consent.
	pctx := s.buildPreflightContextForWorkspace(ws, true)
	pctx.Network = "off"
	pctx.AllowLargeDownload = false

	var wsLease *jobs.WorkspaceLease
	leaseTransferred := false
	if !check {
		var lerr error
		wsLease, lerr = mgr.HoldWorkspace()
		if lerr != nil {
			writeJobsError(w, lerr, jobServerErrorShape)
			return
		}
		defer func() {
			if !leaseTransferred && wsLease != nil {
				wsLease.Release()
			}
		}()
	}

	res, err := wf.PrepareAlternateOutput(callCtx, jobs.AlternateOutputRequest{
		Job:              snapshotToPreflightJobMap(origSnap),
		Outdir:           outdir,
		Check:            check,
		AllowOnlineOnly:  allowOnlineOnly,
		OnlineOnlyDigest: onlineOnlyDigest,
		Context:          pctx,
	})
	if !s.isCurrentWorkspace(ws.generation) {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, jobServerErrorShape)
		return
	}
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	if check {
		writeJSON(w, http.StatusOK, res.Estimate)
		return
	}
	if res.Submission == nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Code:    "internal",
			Message: "Preflight returned an empty submission.",
		}, jobServerErrorShape)
		return
	}

	approvedOnlineOnly, err := jobs.ValidateSubmissionAdmission(res.Submission, pctx, allowOnlineOnly, onlineOnlyDigest)
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}

	kind := res.Submission.Kind
	if kind == "" {
		kind = jobs.KindJob
	}
	s.workspaceMu.RLock()
	if s.workspace.generation != ws.generation {
		s.workspaceMu.RUnlock()
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_changed",
			Message: "The job server changed. Refresh and try again.",
		}, jobServerErrorShape)
		return
	}
	leaseTransferred = true
	snap, err := mgr.Submit(jobs.SubmitRequest{
		ID:                 newJobID,
		Op:                 res.Submission.Op,
		Kind:               kind,
		Params:             res.Submission.Params,
		WriteFolders:       res.Submission.WriteFolders,
		Card:               origSnap.Card(),
		RerunOf:            origSnap.ID(),
		ApprovedOnlineOnly: approvedOnlineOnly,
		Origin:             origSnap.Origin(),
		HeldWorkspaceLease: wsLease,
	})
	s.workspaceMu.RUnlock()
	if err != nil {
		writeJobsError(w, err, jobServerErrorShape)
		return
	}
	writeJSON(w, http.StatusAccepted, snap.View(jobs.ViewOptions{}))
}

func snapshotToPreflightJobMap(snap *jobs.JobSnapshot) map[string]any {
	view := snap.View(jobs.ViewOptions{Full: true})
	m := map[string]any{
		"id":      view.ID,
		"op":      view.Op,
		"kind":    string(view.Kind),
		"status":  string(view.Status),
		"created": view.Created,
		"params":  view.Params,
	}
	if view.Started != "" {
		m["started"] = view.Started
	}
	if snap.IsolatedOutdir() {
		m["isolated_outdir"] = true
	}
	if view.Lane != "" {
		m["lane"] = view.Lane
	}
	return m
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
func parseSubmittedOrigin(header string, local bool, op string, params map[string]any) (*jobs.JobOrigin, error) {
	if !local {
		return nil, nil
	}
	if isAutomaticOriginOp(op, params) {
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
