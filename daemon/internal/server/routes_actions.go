package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	resultCardSuffix   = ".card.html"
	maxResultCardBytes = 8 << 20 // 8 MiB bound for Classic result cards
)

type activeActionRun struct {
	mu        sync.Mutex
	stop      func()
	detached  bool
	cancelled bool
}

func (a *activeActionRun) setStop(fn func()) {
	a.mu.Lock()
	a.stop = fn
	cancelled := a.cancelled
	a.mu.Unlock()
	if cancelled && fn != nil {
		fn()
	}
}

func (a *activeActionRun) cancel() {
	a.mu.Lock()
	a.cancelled = true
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
					if sv, ok := item.(string); ok && sv != "" {
						parts = append(parts, sv)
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
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body struct {
		Source  *runner.ManifestLocation `json:"source"`
		Context any                      `json:"context"`
		// Refresh runs a shared `tools list` data source again instead of reusing its cached output.
		Refresh bool `json:"refresh"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Source == nil || body.Source.PageID == "" || body.Source.SectionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid data source location.", Code: "usage"}, false)
		return
	}

	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	dsSpec, err := runner.ResolveDataSource(snap.manifest, *body.Source)
	if err != nil {
		status := http.StatusInternalServerError
		if errors.Is(err, runner.ErrDataSourceNotFound) {
			status = http.StatusNotFound
		}
		writeHTTPError(w, &auth.HTTPError{Status: status, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	runCtx, runCancel := context.WithCancel(r.Context())
	defer runCancel()
	releaseAdmit, herr := s.admitBundleRun(snap.generation, "", nil, runCancel)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer releaseAdmit()

	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	var payload map[string]any
	if isClassicToolsListSource(dsSpec) {
		// The Tools table and the variant-caller matrix share one `tools list` run.
		payload, err = s.classicToolsListPayload(runCtx, snap, dsSpec, cmdCtx, body.Refresh)
		var herr *auth.HTTPError
		if errors.As(err, &herr) {
			writeHTTPError(w, herr, false)
			return
		}
	} else {
		payload, err = runner.RunDataSource(runCtx, dsSpec, cmdCtx, snap.bundleRoot, s.pm, runner.DataSourceOptions{
			Manifest:         snap.manifest,
			UsersWorkspace:   s.activeWorkspaceDir(),
			AppDataDir:       s.cfg.AppSupportDir,
			ExtraEnv:         s.classicCLIExtraEnv(runCtx, nil),
			IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
		})
		if err != nil {
			var dsErr *runner.DataSourceProcessError
			if errors.As(err, &dsErr) && dsErr.Diagnostic.Code == "setup-required" {
				if fallbackPayload, handled, ferr := s.runDataSourceWithConfiguredPython(runCtx, dsSpec, cmdCtx, snap.bundleRoot, snap.manifest); handled {
					payload, err = fallbackPayload, ferr
				}
			}
		}
	}
	if err != nil {
		if errors.Is(err, runner.ErrOnlineOnlyInput) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: err.Error(), Code: "online_only"}, false)
			return
		}
		if errors.Is(err, runner.ErrUnsafeExecutable) || errors.Is(err, runner.ErrUnsafeArgument) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: err.Error(), Code: "invalid_argument"}, false)
			return
		}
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
		s.rememberDynamicActionsIfCurrent(snap.bundleRoot, snap.generation, *body.Source, payload)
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
	// Reject any dynamic action whose executable uses client-controlled placeholders.
	safe := make([]runner.ActionSpec, 0, len(actions))
	for _, act := range actions {
		if act.Command != nil && strings.TrimSpace(act.Command.Executable) != "" {
			if runner.ValidateCommandExecutable(act.Command.Executable) != nil {
				continue
			}
		}
		safe = append(safe, act)
	}
	s.dynamicActions[key] = safe
}

func (s *Server) handleRunStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body struct {
		Action       *runner.ActionReference `json:"action"`
		Context      any                     `json:"context"`
		RunID        string                  `json:"runID"`
		Force        bool                    `json:"force"`
		ValidateArgs bool                    `json:"validateArguments"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Action == nil || body.Action.PageID == "" || body.Action.SectionID == "" || body.Action.ActionID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid action reference.", Code: "usage"}, false)
		return
	}

	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	resolvedAction, err := runner.ResolveActionReference(snap.manifest, *body.Action, snap.dynamicActions)
	if err != nil {
		status := http.StatusNotFound
		if errors.Is(err, runner.ErrActionAmbiguous) {
			status = http.StatusConflict
		}
		writeHTTPError(w, &auth.HTTPError{Status: status, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	cmdCtx.LastResultDocumentPaths = s.readLastResultDocPaths(snap.bundleRoot)

	action := resolvedAction
	if body.Force {
		action, err = runner.ActionWithForce(r.Context(), resolvedAction, cmdCtx, snap.bundleRoot, s.cfg.IsOnlineOnlyPath)
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
	}

	runID := strings.TrimSpace(body.RunID)
	active := &activeActionRun{}
	stopCtx, stopCancel := context.WithCancel(s.serverCtx)
	defer stopCancel()

	// Atomically verify bundle generation & register run BEFORE starting process or streaming.
	releaseAdmit, herr := s.admitBundleRun(snap.generation, runID, active, stopCancel)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer releaseAdmit()

	var stoppedByUser bool
	var stopFlagMu sync.Mutex
	var serverStopFn func()
	wasStopped := func() bool {
		stopFlagMu.Lock()
		defer stopFlagMu.Unlock()
		return stoppedByUser
	}
	active.setStop(func() {
		stopFlagMu.Lock()
		stoppedByUser = true
		fn := serverStopFn
		stopFlagMu.Unlock()
		if fn != nil {
			fn()
		}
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

	resultSpec := runner.ResultDocumentSpecFor(snap.manifest, action)

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.bindCancel(stopCtx, func() {
		if wasStopped() {
			// Stop the process, not the connection. Expiring a healthy output write
			// immediately breaks the HTTP stream before it can deliver "cancelled".
			sw.interrupt(defaultTerminalStreamWriteTimeout)
			return
		}
		sw.Interrupt()
	})
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	historyJobID := ""
	startedAtMS := time.Now().UTC().UnixMilli()
	if !action.Quiet {
		historyJobID = newUUIDv4()
		s.liveJobCards.Start(snap.bundleRoot, historyJobID)
	}

	var savedCard *SavedResultCard
	completed := false
	res, runErr := s.runActionPreferringServer(
		stopCtx,
		action,
		cmdCtx,
		snap.bundleRoot,
		snap.generation,
		snap.manifest,
		resultSpec,
		body.ValidateArgs,
		historyJobID,
		func(fn func()) {
			stopFlagMu.Lock()
			serverStopFn = fn
			stopFlagMu.Unlock()
		},
		func(ev map[string]any) {
			evType, _ := ev["type"].(string)
			if evType == "start" {
				_ = sw.Emit(ev)
				if runID != "" {
					_ = sw.Emit(map[string]any{"type": "stop-available"})
				}
				return
			}
			if evType == "complete" {
				completed = true
				// Any action may install or remove tools: drop cached tool lists before the
				// client hears the run ended and loads them again.
				s.invalidateToolsCache()
				if historyJobID != "" {
					switch resObj := ev["result"].(type) {
					case *runner.ActionRunResult:
						if resObj != nil && resObj.ResultDocument != nil {
							if card := s.computeSavedResultCard(r.Context(), resObj.ResultDocument, snap.bundleRoot); card != nil {
								savedCard = card
								s.liveJobCards.Remember(snap.bundleRoot, historyJobID, *card)
								resObj.HistoryCardID = historyJobID
							}
						}
					case map[string]any:
						if docObj, ok := resObj["resultDocument"].(*runner.ResultDocument); ok && docObj != nil {
							if card := s.computeSavedResultCard(r.Context(), docObj, snap.bundleRoot); card != nil {
								savedCard = card
								s.liveJobCards.Remember(snap.bundleRoot, historyJobID, *card)
								resObj["historyCardID"] = historyJobID
							}
						}
					}
				}
				_ = sw.EmitTerminal(ev)
				return
			}
			_ = sw.Emit(ev)
		},
	)

	if !completed {
		s.invalidateToolsCache()
	}

	// Persist non-quiet run history in bundleRoot/state.json.
	if historyJobID != "" {
		if savedCard == nil && completed && res.ResultDocument != nil {
			if card := s.computeSavedResultCard(r.Context(), res.ResultDocument, snap.bundleRoot); card != nil {
				savedCard = card
				s.liveJobCards.Remember(snap.bundleRoot, historyJobID, *card)
			}
		}
		kind := "success"
		warningCount := 0
		var exitCode any
		if completed {
			if res.ResultDocument != nil {
				warningCount = len(res.ResultDocument.Warnings)
			}
			if res.ExitCode != nil {
				exitCode = *res.ExitCode
				if *res.ExitCode != 0 {
					kind = classicExitCodeSeverity(snap.manifest, *res.ExitCode)
				}
			} else if res.Signal != "" {
				kind = "error"
			}
			if kind == "success" && res.ResultDocument != nil {
				if res.ResultDocument.Status == "failed" {
					kind = "error"
				} else if warningCount > 0 {
					kind = "warning"
				}
			}
		} else if runErr != nil {
			var unknownErr *jobStatusUnknownError
			switch {
			case errors.As(runErr, &unknownErr):
				kind = "unknown"
			case errors.Is(runErr, errJobCancelled), wasStopped() && errors.Is(runErr, runner.ErrProcessCancelled):
				kind = "cancelled"
			default:
				kind = "error"
			}
		}
		entry := map[string]any{
			"id":           historyJobID,
			"actionID":     action.ID,
			"title":        action.Title,
			"kind":         kind,
			"startedAt":    startedAtMS,
			"finishedAt":   time.Now().UTC().UnixMilli(),
			"warningCount": warningCount,
		}
		if primary := classicJobPrimaryFile(&action, cmdCtx, snap.manifest); primary != "" {
			entry["primaryFile"] = primary
		}
		if res.ResultDocument != nil && res.ResultDocument.ManifestPath != nil && *res.ResultDocument.ManifestPath != "" {
			entry["resultDocumentPath"] = *res.ResultDocument.ManifestPath
		}
		if exitCode != nil {
			entry["exitCode"] = exitCode
		}
		if savedCard != nil {
			entry["resultCard"] = map[string]any{
				"path":   savedCard.Path,
				"sha256": savedCard.SHA256,
			}
		}
		s.recordRunHistoryEntry(snap.bundleRoot, snap.generation, entry)
	}

	if runErr != nil {
		var unknownErr *jobStatusUnknownError
		if errors.As(runErr, &unknownErr) {
			_ = sw.EmitTerminal(map[string]any{"type": "status-unknown", "jobID": unknownErr.jobID})
			return
		}
		if errors.Is(runErr, errJobCancelled) || (wasStopped() && errors.Is(runErr, runner.ErrProcessCancelled)) {
			_ = sw.EmitTerminal(map[string]any{"type": "cancelled"})
			return
		}
		if errors.Is(runErr, runner.ErrOnlineOnlyInput) {
			_ = sw.EmitTerminal(map[string]any{"type": "error", "code": "online_only", "error": runErr.Error()})
			return
		}
		if errors.Is(runErr, runner.ErrUnsafeExecutable) || errors.Is(runErr, runner.ErrUnsafeArgument) {
			_ = sw.EmitTerminal(map[string]any{"type": "error", "code": "invalid_argument", "error": runErr.Error()})
			return
		}
		_ = sw.EmitTerminal(map[string]any{"type": "error", "error": runErr.Error()})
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
	var body struct {
		Target  map[string]any    `json:"target"`
		Context any               `json:"context"`
		Labels  map[string]string `json:"labels"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Target == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Missing precheck target.", Code: "usage"}, false)
		return
	}
	if kind, _ := body.Target["kind"].(string); kind == "setup" {
		eval, err := runner.EvaluateSetupInstallSizePrecheck(r.Context(), snap.manifest, body.Labels, snap.bundleRoot)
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
	action, err := runner.ResolveActionReference(snap.manifest, ref, snap.dynamicActions)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	eval, err := runner.EvaluatePrecheck(r.Context(), action.Precheck, cmdCtx, body.Labels, snap.bundleRoot)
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
	var manifest *runner.BundleManifest
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil && herr.Code != "bundle_unavailable" {
		writeHTTPError(w, herr, false)
		return
	}
	if herr == nil {
		bundleRoot = snap.bundleRoot
		manifest = snap.manifest
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, manifest, bundleRoot)
	vals, err := runner.FileStateValues(r.Context(), cmdCtx, bundleRoot, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"values": vals})
}

// handleResultCard enforces Classic's result-card rules:
// requires .card.html suffix + remembered output authorization, checks online-only metadata,
// opens non-blocking and verifies regular file + size limit BEFORE reading, and caps the read.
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
	if err != nil || !strings.HasSuffix(resolved, resultCardSuffix) || opener.ValidatePathForOS(resolved, runtime.GOOS) != nil || !s.resultPaths.Has(resolved) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Only result cards listed in an action's result can be shown.", Code: "forbidden"}, false)
		return
	}
	// Ensure symlinked paths also resolve to a .card.html file.
	if canonical, cerr := filepath.EvalSymlinks(resolved); cerr == nil && !strings.HasSuffix(canonical, resultCardSuffix) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Only result cards listed in an action's result can be shown.", Code: "forbidden"}, false)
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

	var data []byte
	readErr := dataless.WithoutMaterialization(func() error {
		f, st, oerr := confined.OpenRegularReadOnlyNonBlocking(resolved)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		if st.Size() > maxResultCardBytes {
			return confined.ErrTooLarge
		}
		b, rerr := io.ReadAll(io.LimitReader(f, maxResultCardBytes+1))
		if rerr != nil {
			return rerr
		}
		if int64(len(b)) > maxResultCardBytes {
			return confined.ErrTooLarge
		}
		data = b
		return nil
	})
	if readErr != nil {
		switch {
		case errors.Is(readErr, os.ErrNotExist), errors.Is(readErr, confined.ErrNotRegular):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Result card not found.", Code: "not_found"}, false)
		case errors.Is(readErr, confined.ErrTooLarge):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Result card exceeds maximum size.", Code: "too_large"}, false)
		default:
			writeHTTPError(w, readErr, false)
		}
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"path": resolved,
		"name": filepath.Base(resolved),
		"html": string(data),
	})
}

func (s *Server) handleExistingOutput(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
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
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	action, err := runner.ResolveActionReference(snap.manifest, *body.Action, snap.dynamicActions)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	cfgOutdir, cfgFile := s.loadConfiguredOutputDir(snap.manifest, snap.bundleRoot)
	res, realOutdir, err := runner.FindExistingOutput(r.Context(), snap.manifest, action, cmdCtx, snap.bundleRoot, runner.ExistingOutputOptions{
		ConfiguredOutputDir: cfgOutdir,
		ConfigFilePath:      cfgFile,
		IsOnlineOnlyPath:    s.cfg.IsOnlineOnlyPath,
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	if res.Document != nil && realOutdir != "" {
		s.RememberResultPaths(realOutdir, res.Document.Paths()...)
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleActionStatus(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		Actions []runner.ActionReference `json:"actions"`
		Context any                      `json:"context"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	cmdCtx := s.parseCommandContextFromBody(body.Context, snap.manifest, snap.bundleRoot)
	cfgOutdir, cfgFile := s.loadConfiguredOutputDir(snap.manifest, snap.bundleRoot)
	statuses, err := runner.EvaluateActionStatuses(r.Context(), snap.manifest, snap.dynamicActions, body.Actions, cmdCtx, snap.bundleRoot, runner.ExistingOutputOptions{
		ConfiguredOutputDir: cfgOutdir,
		ConfigFilePath:      cfgFile,
		IsOnlineOnlyPath:    s.cfg.IsOnlineOnlyPath,
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"statuses": statuses})
}

func (s *Server) loadConfiguredOutputDir(manifest *runner.BundleManifest, bundleRoot string) (outDir string, configFile string) {
	wsDir := s.activeWorkspaceDir()
	ctrl, err := runner.FindConfigEditorControl(manifest, "wgs_settings")
	if err == nil && ctrl != nil {
		state := s.readBundleState(bundleRoot)
		savedPaths, _ := state["configFilePaths"].(map[string]any)
		reqPath := ""
		if savedPaths != nil {
			reqPath, _ = savedPaths["wgs_settings"].(string)
		}
		if target, herr := resolveClassicConfigPath(ctrl, reqPath, bundleRoot, wsDir, s.cfg.AppSupportDir); herr == nil {
			configFile = target
		}
	}
	if configFile == "" {
		configFile = s.activeConfigFilePath()
	}
	if configFile == "" {
		return "", ""
	}
	doc, err := s.readCachedConfigTOMLDoc(configFile)
	if err != nil {
		return "", configFile
	}
	if raw, ok := doc["output_directory"].(string); ok && strings.TrimSpace(raw) != "" {
		base := wsDir
		if base == "" {
			base = bundleRoot
		}
		outDir = runner.ResolveUserPath(strings.TrimSpace(raw), base)
	}
	return outDir, configFile
}

func (s *Server) readLastResultDocPaths(bundleRoot string) *runner.LastResultDocumentPaths {
	if bundleRoot == "" {
		return nil
	}
	canonicalRoot, err := confined.CanonicalRoot(bundleRoot)
	if err != nil {
		return nil
	}
	out := &runner.LastResultDocumentPaths{}
	if meta, err := confined.StatInDirNoFollow(canonicalRoot, ".last-results/last.json"); err == nil && meta.IsRegular && !meta.IsSymlink {
		out.Last = filepath.Join(canonicalRoot, ".last-results", "last.json")
	}
	if meta, err := confined.StatInDirNoFollow(canonicalRoot, ".last-results/last-failed.json"); err == nil && meta.IsRegular && !meta.IsSymlink {
		out.LastFailed = filepath.Join(canonicalRoot, ".last-results", "last-failed.json")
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
	canonicalRoot, err := confined.CanonicalRoot(bundleRoot)
	if err != nil {
		return
	}
	// Refuse to follow a symlinked .last-results directory outside bundleRoot.
	if meta, serr := confined.StatInDirNoFollow(canonicalRoot, ".last-results"); serr == nil {
		if meta.IsSymlink || !meta.IsDir {
			return
		}
	}
	raw, err := json.MarshalIndent(doc.Raw, "", "  ")
	if err != nil {
		return
	}
	dir := filepath.Join(canonicalRoot, ".last-results")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return
	}
	if meta, serr := confined.StatInDirNoFollow(canonicalRoot, ".last-results/last.json"); serr != nil || (meta.IsRegular && !meta.IsSymlink) {
		_ = writeFileAtomic(filepath.Join(dir, "last.json"), append(raw, '\n'), 0o600)
	}
	if doc.Status != "ok" && doc.Status != "succeeded" {
		if meta, serr := confined.StatInDirNoFollow(canonicalRoot, ".last-results/last-failed.json"); serr != nil || (meta.IsRegular && !meta.IsSymlink) {
			_ = writeFileAtomic(filepath.Join(dir, "last-failed.json"), append(raw, '\n'), 0o600)
		}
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
