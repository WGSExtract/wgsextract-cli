package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

type activeActionRun struct {
	mu       sync.Mutex
	stop     func()
	detached bool
}

func (a *activeActionRun) setStop(fn func()) {
	a.mu.Lock()
	a.stop = fn
	a.mu.Unlock()
}

func (a *activeActionRun) cancel() {
	a.mu.Lock()
	fn := a.stop
	a.mu.Unlock()
	if fn != nil {
		fn()
	}
}

func (a *activeActionRun) setDetached() {
	a.mu.Lock()
	a.detached = true
	a.mu.Unlock()
}

func (a *activeActionRun) isDetached() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.detached
}

func (s *Server) requireDesktopRoute(w http.ResponseWriter, r *http.Request, info requestAuthInfo) bool {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return false
	}
	return true
}

func (s *Server) assertCurrentBundleGenerationHeader(r *http.Request) *auth.HTTPError {
	raw := strings.TrimSpace(r.Header.Get("X-WGSE-Bundle-Generation"))
	if raw == "" {
		return nil
	}
	requested, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
	}
	s.bundleMu.RLock()
	cur := s.bundleGeneration
	changing := s.setupContextChanging
	s.bundleMu.RUnlock()
	if changing || requested != cur {
		return &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
	}
	return nil
}

func (s *Server) assertCurrentWorkspaceRevisionHeader(r *http.Request) *auth.HTTPError {
	raw := r.Header.Get("X-WGSE-Workspace-Revision")
	if raw == "" {
		return nil
	}
	s.bundleMu.RLock()
	cur := s.workspaceMoveRevision
	s.bundleMu.RUnlock()
	if cur != "" && raw != cur {
		return &auth.HTTPError{Status: http.StatusConflict, Message: "workspaceMoveStale", Code: "workspaceMoveStale"}
	}
	return nil
}

func (s *Server) parseCommandContextFromBody(raw any, manifest *runner.BundleManifest, bundleRoot string) runner.CommandContext {
	ctx := runner.CommandContext{
		BundleRootPath:     bundleRoot,
		UsersWorkspacePath: s.activeWorkspaceDir(),
		MultiPathControls:  runner.MultiPathControlsFromManifest(manifest),
	}
	if home, err := os.UserHomeDir(); err == nil {
		ctx.HomePath = home
	}
	m, ok := raw.(map[string]any)
	if !ok || m == nil {
		return ctx
	}
	if b, ok := m["setupReady"].(bool); ok {
		ctx.SetupReady = b
	}
	if u, ok := m["uiMode"].(string); ok {
		ctx.UIMode = u
	}
	if fv, ok := m["fieldValues"].(map[string]any); ok {
		ctx.FieldValues = fv
	}
	if cv, ok := m["configValues"].(map[string]any); ok {
		ctx.ConfigValues = cv
	}
	if rv, ok := m["rowValues"].(map[string]any); ok {
		ctx.RowValues = rv
	}
	if co, ok := m["checkedOptions"].(map[string]any); ok {
		checked := make(map[string]string, len(co))
		for k, v := range co {
			switch x := v.(type) {
			case string:
				checked[k] = x
			case []any:
				parts := make([]string, 0, len(x))
				for _, item := range x {
					if s, ok := item.(string); ok && s != "" {
						parts = append(parts, s)
					}
				}
				checked[k] = strings.Join(parts, " ")
			}
		}
		ctx.CheckedOptions = checked
	}
	return ctx
}

func (s *Server) handleDataSource(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body struct {
		Source  *runner.ManifestLocation `json:"source"`
		Context any                      `json:"context"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Source == nil || body.Source.PageID == "" || body.Source.SectionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid data source location.", Code: "usage"}, false)
		return
	}

	bundleRoot, manifest, gen, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	dsSpec, err := runner.ResolveDataSource(manifest, *body.Source)
	if err != nil {
		status := http.StatusInternalServerError
		if errors.Is(err, runner.ErrDataSourceNotFound) {
			status = http.StatusNotFound
		}
		writeHTTPError(w, &auth.HTTPError{Status: status, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	cmdCtx := s.parseCommandContextFromBody(body.Context, manifest, bundleRoot)
	payload, err := runner.RunDataSource(r.Context(), dsSpec, cmdCtx, bundleRoot, s.pm, runner.DataSourceOptions{
		UsersWorkspace:   s.activeWorkspaceDir(),
		AppDataDir:       s.cfg.AppSupportDir,
		IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
	})
	if err != nil {
		var dsErr *runner.DataSourceProcessError
		if errors.As(err, &dsErr) {
			writeJSON(w, http.StatusInternalServerError, map[string]any{
				"error":           dsErr.Error(),
				"dataSourceError": dsErr.Diagnostic,
			})
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: err.Error()}, false)
		return
	}

	// Cache dynamic rowActions/actions scoped to (bundleRoot, bundleGeneration), matching actions.ts.
	if body.Source.ControlID != "" && body.Source.SettingID == "" {
		s.rememberDynamicActionsIfCurrent(bundleRoot, gen, *body.Source, payload)
	}
	writeJSON(w, http.StatusOK, payload)
}

func (s *Server) rememberDynamicActionsIfCurrent(bundleRoot string, gen int64, loc runner.ManifestLocation, payload map[string]any) {
	s.bundleMu.Lock()
	defer s.bundleMu.Unlock()
	if s.setupContextChanging || s.bundleRoot != bundleRoot || s.bundleGeneration != gen {
		return
	}
	if s.dynamicActions == nil {
		s.dynamicActions = make(map[string][]runner.ActionSpec)
	}
	key := runner.LocationKey(loc)
	rawActions := payload["rowActions"]
	if rawActions == nil {
		rawActions = payload["actions"]
	}
	if rawActions == nil {
		delete(s.dynamicActions, key)
		return
	}
	encoded, err := json.Marshal(rawActions)
	if err != nil {
		return
	}
	var actions []runner.ActionSpec
	if err := json.Unmarshal(encoded, &actions); err != nil {
		return
	}
	s.dynamicActions[key] = actions
}

func (s *Server) handleRunStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body struct {
		Action           *runner.ActionReference `json:"action"`
		Context          any                     `json:"context"`
		RunID            string                  `json:"runID"`
		Force            bool                    `json:"force"`
		ValidateArgs     bool                    `json:"validateArguments"`
		RejectOnlineOnly bool                    `json:"rejectOnlineOnly"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Action == nil || body.Action.PageID == "" || body.Action.SectionID == "" || body.Action.ActionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid action reference.", Code: "usage"}, false)
		return
	}

	bundleRoot, manifest, gen, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	s.bundleMu.RLock()
	dyn := copyDynamicActions(s.dynamicActions)
	s.bundleMu.RUnlock()

	action, err := runner.ResolveActionReference(manifest, *body.Action, dyn)
	if err != nil {
		status := http.StatusNotFound
		if errors.Is(err, runner.ErrActionAmbiguous) {
			status = http.StatusConflict
		}
		writeHTTPError(w, &auth.HTTPError{Status: status, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	// Re-check bundle generation after resolution.
	s.bundleMu.RLock()
	stillCurrent := !s.setupContextChanging && s.bundleRoot == bundleRoot && s.bundleGeneration == gen
	s.bundleMu.RUnlock()
	if !stillCurrent {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}, false)
		return
	}

	runID := strings.TrimSpace(body.RunID)
	active := &activeActionRun{}
	if runID != "" {
		s.activeRunsMu.Lock()
		if _, dup := s.activeRuns[runID]; dup {
			s.activeRunsMu.Unlock()
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Run ID is already in use.", Code: "conflict"}, false)
			return
		}
		s.activeRuns[runID] = active
		s.activeRunsMu.Unlock()
		defer func() {
			s.activeRunsMu.Lock()
			delete(s.activeRuns, runID)
			s.activeRunsMu.Unlock()
		}()
	}

	stopCtx, stopCancel := context.WithCancel(s.serverCtx)
	defer stopCancel()

	var stoppedByUser bool
	var stopFlagMu sync.Mutex
	active.setStop(func() {
		stopFlagMu.Lock()
		stoppedByUser = true
		stopFlagMu.Unlock()
		stopCancel()
	})

	// Cancel run on HTTP client disconnect unless explicitly detached via /api/run/detach.
	go func() {
		select {
		case <-r.Context().Done():
			if !active.isDetached() {
				stopCancel()
			}
		case <-stopCtx.Done():
		}
	}()

	cmdCtx := s.parseCommandContextFromBody(body.Context, manifest, bundleRoot)
	cmdCtx.LastResultDocumentPaths = s.readLastResultDocPaths(bundleRoot)
	resultSpec := runner.ResultDocumentSpecFor(manifest, action)

	sw := newEventStreamWriter(w, r)
	sw.Start()
	defer sw.Close()

	_, runErr := runner.RunAction(stopCtx, action, cmdCtx, bundleRoot, s.pm, func(ev runner.ActionEvent) {
		if ev.Type == "start" {
			_ = sw.Emit(ev)
			if runID != "" {
				_ = sw.Emit(map[string]any{"type": "stop-available"})
			}
			return
		}
		if ev.Type == "complete" && ev.Result != nil {
			if ev.Result.ResultDocument != nil {
				s.RememberResultPaths(bundleRoot, ev.Result.ResultDocument.Paths()...)
				s.saveLastResultDocument(bundleRoot, ev.Result.ResultDocument)
			}
			ev.Result.LastResultDocumentPaths = s.readLastResultDocPaths(bundleRoot)
		}
		_ = sw.Emit(ev)
	}, runner.ActionOptions{
		ResultSpec:             resultSpec,
		UsersWorkspace:         s.activeWorkspaceDir(),
		AppDataDir:             s.cfg.AppSupportDir,
		ValidatePlaceholders:   body.ValidateArgs,
		RejectOnlineOnlyInputs: body.RejectOnlineOnly,
		IsOnlineOnlyPath:       s.cfg.IsOnlineOnlyPath,
	})

	if runErr != nil {
		stopFlagMu.Lock()
		wasStopped := stoppedByUser
		stopFlagMu.Unlock()
		if wasStopped && errors.Is(runErr, runner.ErrProcessCancelled) {
			_ = sw.Emit(map[string]any{"type": "cancelled"})
			return
		}
		if errors.Is(runErr, runner.ErrOnlineOnlyInput) {
			_ = sw.Emit(map[string]any{"type": "error", "code": "online_only", "error": runErr.Error()})
			return
		}
		_ = sw.Emit(map[string]any{"type": "error", "error": runErr.Error()})
	}
}

func (s *Server) handleRunStop(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		RunID string `json:"runID"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	runID := strings.TrimSpace(body.RunID)
	if runID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected runID.", Code: "usage"}, false)
		return
	}
	s.activeRunsMu.Lock()
	active := s.activeRuns[runID]
	s.activeRunsMu.Unlock()
	if active != nil {
		active.cancel()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleRunDetach(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		RunIDs []string `json:"runIDs"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.RunIDs == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected run IDs.", Code: "usage"}, false)
		return
	}
	for _, id := range body.RunIDs {
		if id == "" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected run IDs.", Code: "usage"}, false)
			return
		}
	}
	s.activeRunsMu.Lock()
	for _, id := range body.RunIDs {
		if active, ok := s.activeRuns[id]; ok {
			active.setDetached()
		}
	}
	s.activeRunsMu.Unlock()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handlePrecheck(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Target  map[string]any    `json:"target"`
		Context any               `json:"context"`
		Labels  map[string]string `json:"labels"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	bundleRoot, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Target == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Missing precheck target.", Code: "usage"}, false)
		return
	}
	if kind, _ := body.Target["kind"].(string); kind == "setup" {
		eval, err := runner.EvaluateSetupInstallSizePrecheck(r.Context(), manifest, body.Labels, bundleRoot)
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		writeJSON(w, http.StatusOK, eval)
		return
	}
	ref := runner.ActionReference{
		PageID:    stringFromMap(body.Target, "pageID"),
		SectionID: stringFromMap(body.Target, "sectionID"),
		ControlID: stringFromMap(body.Target, "controlID"),
		ActionID:  stringFromMap(body.Target, "actionID"),
	}
	if ref.PageID == "" || ref.SectionID == "" || ref.ActionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid precheck target.", Code: "usage"}, false)
		return
	}
	s.bundleMu.RLock()
	dyn := copyDynamicActions(s.dynamicActions)
	s.bundleMu.RUnlock()
	action, err := runner.ResolveActionReference(manifest, ref, dyn)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, manifest, bundleRoot)
	eval, err := runner.EvaluatePrecheck(r.Context(), action.Precheck, cmdCtx, body.Labels, bundleRoot)
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, eval)
}

func (s *Server) handleFileState(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Context any `json:"context"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	bundleRoot := s.activeBundleRoot()
	manifest, _ := s.currentManifest()
	cmdCtx := s.parseCommandContextFromBody(body.Context, manifest, bundleRoot)
	vals, err := runner.FileStateValues(r.Context(), cmdCtx, bundleRoot, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"values": vals})
}

func (s *Server) handleResultCard(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Path string `json:"path"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.Path) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty path.", Code: "usage"}, false)
		return
	}
	baseDir := s.activeBundleRoot()
	if baseDir == "" {
		baseDir = s.activeWorkspaceDir()
	}
	s.refreshLastResultDocuments()
	resolved := body.Path
	if !filepath.IsAbs(resolved) {
		resolved = filepath.Join(baseDir, resolved)
	}
	resolved, err := filepath.Abs(resolved)
	if err != nil || opener.ValidatePathForOS(resolved, runtime.GOOS) != nil || !s.resultPaths.Has(resolved) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Only files listed in an action's result can be opened.", Code: "forbidden"}, false)
		return
	}
	isOnlineOnly := s.cfg.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	if online, oerr := isOnlineOnly(r.Context(), resolved); oerr != nil || online {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Result card is stored online-only and has not been downloaded locally.", Code: "online_only"}, false)
		return
	}
	data, err := os.ReadFile(resolved)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Result card not found.", Code: "not_found"}, false)
			return
		}
		writeHTTPError(w, err, false)
		return
	}
	if len(data) > maxResultDocumentBytes {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Result card exceeds maximum size.", Code: "too_large"}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"path": resolved,
		"html": string(data),
	})
}

func (s *Server) handleExistingOutput(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Action  *runner.ActionReference `json:"action"`
		Context any                     `json:"context"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Action == nil || body.Action.PageID == "" || body.Action.SectionID == "" || body.Action.ActionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid action reference.", Code: "usage"}, false)
		return
	}
	_, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	s.bundleMu.RLock()
	dyn := copyDynamicActions(s.dynamicActions)
	s.bundleMu.RUnlock()
	if _, err := runner.ResolveActionReference(manifest, *body.Action, dyn); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"existing": []any{}})
}

func (s *Server) readLastResultDocPaths(bundleRoot string) *runner.LastResultDocumentPaths {
	if bundleRoot == "" {
		return nil
	}
	out := &runner.LastResultDocumentPaths{}
	lastPath := filepath.Join(bundleRoot, ".last-results", "last.json")
	if info, err := os.Stat(lastPath); err == nil && info.Mode().IsRegular() {
		out.Last = lastPath
	}
	lastFailed := filepath.Join(bundleRoot, ".last-results", "last-failed.json")
	if info, err := os.Stat(lastFailed); err == nil && info.Mode().IsRegular() {
		out.LastFailed = lastFailed
	}
	if out.Last == "" && out.LastFailed == "" {
		return nil
	}
	return out
}

func (s *Server) saveLastResultDocument(bundleRoot string, doc *runner.ResultDocument) {
	if bundleRoot == "" || doc == nil || doc.Raw == nil {
		return
	}
	raw, err := json.MarshalIndent(doc.Raw, "", "  ")
	if err != nil {
		return
	}
	dir := filepath.Join(bundleRoot, ".last-results")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return
	}
	_ = writeFileAtomic(filepath.Join(dir, "last.json"), append(raw, '\n'), 0o600)
	if doc.Status != "ok" && doc.Status != "succeeded" {
		_ = writeFileAtomic(filepath.Join(dir, "last-failed.json"), append(raw, '\n'), 0o600)
	}
}

func copyDynamicActions(src map[string][]runner.ActionSpec) map[string][]runner.ActionSpec {
	if len(src) == 0 {
		return nil
	}
	cp := make(map[string][]runner.ActionSpec, len(src))
	for k, v := range src {
		slice := make([]runner.ActionSpec, len(v))
		copy(slice, v)
		cp[k] = slice
	}
	return cp
}

func stringFromMap(m map[string]any, key string) string {
	s, _ := m[key].(string)
	return s
}
