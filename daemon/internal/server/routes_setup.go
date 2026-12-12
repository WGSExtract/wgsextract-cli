package server

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

var nextSetupToolNameRe = regexp.MustCompile(`^[A-Za-z0-9][\w.-]{0,47}$`)

// WorkspaceMoveTarget describes a workspace relocation request for POST /api/workspace-location/move.
type WorkspaceMoveTarget struct {
	Folder    string         `json:"folder,omitempty"`
	ControlID string         `json:"controlID,omitempty"`
	Key       string         `json:"key,omitempty"`
	Expected  map[string]any `json:"expected,omitempty"`
}

// checkDownloadPolicy implements the single fail-closed download consent & network-mode gate
// for automatic setup, manual setup, bootstrap-reference-library, and optional tool installs.
// Pending first-launch consent ALWAYS denies downloads, and unknown network cost maps to "low".
func (s *Server) checkDownloadPolicy(automatic, allowLargeDownload, isToolInstall bool) *auth.HTTPError {
	st := s.readNetworkSettingsState()
	if st.Consent == "pending" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Choose your network preferences before running downloads.",
			Code:    "network_forbidden",
		}
	}
	if st.EffectiveMode == "off" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Downloads are not allowed by the Network mode setting.",
			Code:    "network_forbidden",
		}
	}
	if automatic {
		if st.Consent != "accepted" || st.EffectiveMode != "full" {
			return &auth.HTTPError{
				Status:  http.StatusForbidden,
				Message: "Automatic setup downloads are not allowed by the Network mode setting.",
				Code:    "network_forbidden",
			}
		}
		return nil
	}
	if isToolInstall {
		if !allowLargeDownload {
			return &auth.HTTPError{
				Status:  http.StatusForbidden,
				Message: "Tool downloads require confirmation and a Network mode other than Off.",
				Code:    "network_forbidden",
			}
		}
		return nil
	}
	// Manual setup / bootstrap: low mode (including automatic with unknown/constrained cost)
	// requires explicit allowLargeDownload confirmation.
	if st.EffectiveMode == "low" && !allowLargeDownload {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Setup downloads are not allowed by the Network mode setting without confirmation.",
			Code:    "network_forbidden",
		}
	}
	return nil
}

func (s *Server) handleSetupStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	s.handleStepStream(w, r, info, true)
}

func (s *Server) handleUninstallStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	s.handleStepStream(w, r, info, false)
}

func (s *Server) handleStepStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo, isSetup bool) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body struct {
		SetupRevision      *int64 `json:"setupRevision"`
		Automatic          bool   `json:"automatic"`
		AllowLargeDownload bool   `json:"allowLargeDownload"`
		PersistResult      bool   `json:"persistResult"`
		Locale             string `json:"locale"`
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

	assertSetupRevision := func() *auth.HTTPError {
		if !isSetup {
			return nil
		}
		s.bundleMu.RLock()
		curRev := s.setupRevision
		changing := s.setupContextChanging
		s.bundleMu.RUnlock()
		if changing || (body.SetupRevision != nil && *body.SetupRevision != curRev) {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}
		}
		return nil
	}

	if herr := assertSetupRevision(); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	confirmedLargeDownload := isSetup && !body.Automatic && body.AllowLargeDownload
	checkSetupNetwork := func() *auth.HTTPError {
		if !isSetup {
			return nil
		}
		if herr := assertSetupRevision(); herr != nil {
			return herr
		}
		return s.checkDownloadPolicy(body.Automatic, confirmedLargeDownload, false)
	}

	if herr := checkSetupNetwork(); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	// Running manual setup after "Not now" (deferred) answers the first-launch question while keeping update checks as set.
	if isSetup && !body.Automatic {
		s.acceptNetworkConsentForSetup()
	}

	runCtx, runCancel := context.WithCancel(r.Context())
	defer runCancel()
	releaseAdmit, herr := s.admitBundleRun(snap.generation, "", nil, runCancel)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer releaseAdmit()

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.BindCancel(runCtx)
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	runOpts := runner.SetupRunOptions{
		UsersWorkspace: s.activeWorkspaceDir(),
		AppDataDir:     s.cfg.AppSupportDir,
		Locker:         s.setupLocker,
		TransformArgs: func(executable string, args []string) ([]string, error) {
			if herr := checkSetupNetwork(); herr != nil {
				return nil, herr
			}
			if confirmedLargeDownload && isBootstrapLibraryCmd(executable, args) {
				return append(append([]string(nil), args...), "--allow-large-download"), nil
			}
			return args, nil
		},
	}

	var (
		summary runner.SetupSummary
		err     error
	)
	if isSetup {
		summary, err = runner.RunSetup(runCtx, snap.manifest, snap.bundleRoot, s.pm, func(ev runner.SetupEvent) {
			if ev.Type == "complete" {
				_ = sw.EmitTerminal(ev)
				return
			}
			_ = sw.Emit(ev)
		}, runOpts)
	} else {
		summary, err = runner.RunUninstall(runCtx, snap.manifest, snap.bundleRoot, s.pm, func(ev runner.SetupEvent) {
			if ev.Type == "complete" {
				_ = sw.EmitTerminal(ev)
				return
			}
			_ = sw.Emit(ev)
		}, runOpts)
	}

	if err != nil {
		_ = sw.EmitTerminal(map[string]any{
			"type": "complete",
			"result": map[string]any{
				"status":  "failed",
				"results": []any{},
				"error":   err.Error(),
			},
		})
		return
	}

	if isSetup && body.PersistResult && runCtx.Err() == nil {
		if assertSetupRevision() == nil {
			compact := make([]map[string]any, 0, len(summary.Results))
			for _, res := range summary.Results {
				compact = append(compact, map[string]any{
					"id":         res.ID,
					"label":      res.Label,
					"status":     res.Status,
					"exitCode":   res.ExitCode,
					"durationMs": res.DurationMs,
				})
			}
			_, _ = s.saveBundleStatePatch(snap.bundleRoot, map[string]any{
				"setupRun": map[string]any{
					"status":      summary.Status,
					"results":     compact,
					"completedAt": time.Now().UTC().Format(time.RFC3339Nano),
				},
			}, func() error {
				if herr := assertSetupRevision(); herr != nil {
					return herr
				}
				return nil
			})
		}
	}

	// Fresh-install recovery: if Setup succeeded and a managed job server is configured
	// (including one that failed initial startup before Setup installed the runtime),
	// start or retry it now and install its ready address into the proxy workspace.
	if isSetup && summary.Status == "ok" && runCtx.Err() == nil {
		if jm := s.currentJobManager(); jm != nil && jm.ActiveAddress() == nil {
			startCtx, cancel := context.WithTimeout(s.serverCtx, 30*time.Second)
			_, _ = s.ensureManagedJobServerForGen(startCtx, snap.generation)
			cancel()
		}
	}
}

func isBootstrapLibraryCmd(executable string, args []string) bool {
	check := func(s string) bool {
		lower := strings.ToLower(s)
		return strings.HasSuffix(lower, "bootstrap-reference-library.sh") ||
			strings.HasSuffix(lower, "bootstrap-reference-library.ps1")
	}
	if check(executable) {
		return true
	}
	for _, a := range args {
		if check(a) {
			return true
		}
	}
	return false
}

func (s *Server) handleSetupReportProblem(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Title   string `json:"title"`
		Details string `json:"details"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), nil)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest.Setup == nil || snap.manifest.Setup.ProblemReport == nil || strings.TrimSpace(snap.manifest.Setup.ProblemReport.URL) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This app has no place to report setup problems.", Code: "not_found"}, false)
		return
	}
	u, err := url.Parse(snap.manifest.Setup.ProblemReport.URL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Invalid problem report URL.", Code: "not_found"}, false)
		return
	}
	q := u.Query()
	if strings.TrimSpace(body.Title) != "" {
		q.Set("title", strings.TrimSpace(body.Title))
	}
	field := snap.manifest.Setup.ProblemReport.Field
	if field == "" {
		field = "body"
	}
	diagLines := []string{
		fmt.Sprintf("OS: %s/%s", runtime.GOOS, runtime.GOARCH),
	}
	if s.cfg.AppVersion != "" {
		diagLines = append(diagLines, "App version: "+s.cfg.AppVersion)
	}
	if snap.manifest.Version != "" {
		diagLines = append(diagLines, "Bundle version: "+snap.manifest.Version)
	}
	if strings.TrimSpace(body.Details) != "" {
		diagLines = append(diagLines, "", strings.TrimSpace(body.Details))
	}
	q.Set(field, strings.Join(diagLines, "\n"))
	u.RawQuery = q.Encode()

	// Open via detached opener strictly OUTSIDE ProcessManager kill list.
	if err := opener.OpenURL(r.Context(), u.String(), s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open problem report URL."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleNextSetup(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), nil)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest.ID != "" && snap.manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	var rawSteps []runner.SetupStep
	if snap.manifest.Setup != nil {
		rawSteps = runner.SetupStepsForPlatform(snap.manifest.Setup.Steps, "")
	}
	steps := make([]map[string]any, 0, len(rawSteps))
	for _, st := range rawSteps {
		steps = append(steps, map[string]any{
			"id":    st.ID,
			"label": st.Label,
		})
	}
	state := s.readBundleState(snap.bundleRoot)
	var lastRun any
	if sr, ok := state["setupRun"].(map[string]any); ok && sr != nil {
		lastRun = sr["status"]
	}
	resp := map[string]any{
		"revision": snap.setupRevision,
		"steps":    steps,
	}
	if lastRun != nil {
		resp["lastRun"] = lastRun
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleNextSetupToolStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Tool          string `json:"tool"`
		Action        string `json:"action"`
		SetupRevision *int64 `json:"setupRevision"`
		AllowDownload bool   `json:"allowDownload"`
		AcceptLicense bool   `json:"acceptLicense"`
		LicenseURL    string `json:"licenseURL"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	install := body.Action == "install"
	if !nextSetupToolNameRe.MatchString(body.Tool) || (!install && body.Action != "remove") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid optional tool action.", Code: "usage"}, false)
		return
	}

	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest.ID != "" && snap.manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	if body.SetupRevision != nil && *body.SetupRevision != snap.setupRevision {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}, false)
		return
	}

	// Single fail-closed download consent & network-mode check before probing.
	if install {
		if herr := s.checkDownloadPolicy(false, body.AllowDownload, true); herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
	}

	// Probe tool inventory to confirm eligibility and license requirement.
	var inv map[string]any
	if s.cfg.ToolsInventoryProvider != nil {
		var err error
		inv, err = s.cfg.ToolsInventoryProvider(r.Context(), true)
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
	} else {
		inv = s.checkNextTools(r.Context(), true)
	}

	var matchedTool map[string]any
	if inv["status"] == "ok" {
		if rawTools, ok := inv["tools"].([]any); ok {
			for _, item := range rawTools {
				m, ok := item.(map[string]any)
				if !ok {
					continue
				}
				if m["name"] == body.Tool && m["group"] == "optional" {
					matchedTool = m
					break
				}
			}
		}
	}
	if matchedTool == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This tool action is no longer available. Check installed tools again.", Code: "conflict"}, false)
		return
	}
	canAct := false
	if install {
		canAct, _ = matchedTool["canInstall"].(bool)
	} else {
		canAct, _ = matchedTool["canUninstall"].(bool)
	}
	if !canAct {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This tool action is no longer available. Check installed tools again.", Code: "conflict"}, false)
		return
	}
	licenseReq, _ := matchedTool["licenseAcceptanceRequired"].(bool)
	if install && licenseReq {
		licMap, _ := matchedTool["license"].(map[string]any)
		licURL, _ := licMap["url"].(string)
		if !body.AcceptLicense || licURL == "" || body.LicenseURL != licURL {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Review and accept the current tool license before installing.", Code: "license_required"}, false)
			return
		}
	}

	actionID := "tool-uninstall"
	if install {
		if licenseReq {
			actionID = "tool-install-licensed"
		} else {
			actionID = "tool-install"
		}
	}
	action, err := runner.ResolveActionReference(snap.manifest, runner.ActionReference{
		PageID:    "tools",
		SectionID: "tool-management",
		ControlID: "tools",
		ActionID:  actionID,
	}, nil)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	// Re-check fail-closed download policy right at dispatch after async tool probe.
	if install {
		if herr := s.checkDownloadPolicy(false, body.AllowDownload, true); herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
	}

	runCtx, runCancel := context.WithCancel(r.Context())
	defer runCancel()
	releaseAdmit, herr := s.admitBundleRun(snap.generation, "", nil, runCancel)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer releaseAdmit()

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.BindCancel(runCtx)
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	runErr := s.setupLocker.WithLock(snap.bundleRoot, func() error {
		if install {
			if herr := s.checkDownloadPolicy(false, body.AllowDownload, true); herr != nil {
				return herr
			}
		}
		_, err := runner.RunAction(runCtx, action, runner.CommandContext{
			BundleRootPath:     snap.bundleRoot,
			UsersWorkspacePath: s.activeWorkspaceDir(),
			RowValues:          map[string]any{"tool": body.Tool},
		}, snap.bundleRoot, s.pm, func(ev runner.ActionEvent) {
			if ev.Type == "complete" {
				_ = sw.EmitTerminal(ev)
				return
			}
			_ = sw.Emit(ev)
		}, runner.ActionOptions{
			Manifest:         snap.manifest,
			UsersWorkspace:   s.activeWorkspaceDir(),
			AppDataDir:       s.cfg.AppSupportDir,
			IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
		})
		return err
	})
	if runErr != nil {
		_ = sw.EmitTerminal(map[string]any{"type": "error", "error": runErr.Error()})
	}
}

func (s *Server) handleNextSetupJobServer(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	logEntries := []string{}
	if jm := s.currentJobManager(); jm != nil {
		logEntries = jm.StartupLog()
	}
	writeJSON(w, http.StatusOK, map[string]any{"log": logEntries})
}

func (s *Server) handleWorkspaceMove(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}

	var body struct {
		Folder    string         `json:"folder"`
		ControlID string         `json:"controlID"`
		Key       string         `json:"key"`
		Expected  map[string]any `json:"expected"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	hasCtrl := body.ControlID != ""
	hasKey := body.Key != ""
	if hasCtrl != hasKey || (body.Expected != nil && (!hasCtrl || !hasKey)) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid workspace move target.", Code: "usage"}, false)
		return
	}

	// Acquire move lock BEFORE starting stream so stale revision/generation checks are
	// re-evaluated atomically under the lock and return HTTP 409/412 cleanly.
	s.workspaceMoveMu.Lock()
	defer s.workspaceMoveMu.Unlock()

	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if s.snapshotWorkspace().nativeJobs != nil || s.mcpHandler != nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_move_unsupported",
			Message: "Workspace moves are not available while native job-manager or MCP mode is active.",
		}, false)
		return
	}

	var snap bundleSnapshot
	if s.cfg.WorkspaceMoveFunc == nil {
		var herr *auth.HTTPError
		snap, herr = s.snapshotBundleForRequest(r.Context(), r)
		if herr != nil {
			// Still allow moving workspace even when no manifest is loaded if workspaceDir is set.
			if s.activeWorkspaceDir() == "" {
				writeHTTPError(w, herr, false)
				return
			}
			snap.bundleRoot = s.activeBundleRoot()
		}
	}

	target := WorkspaceMoveTarget{
		Folder:    strings.TrimSpace(body.Folder),
		ControlID: body.ControlID,
		Key:       body.Key,
		Expected:  body.Expected,
	}

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.BindCancel(r.Context())
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	oldWS := s.activeWorkspaceDir()
	var (
		newWorkspaceDir string
		remaining       string
		err             error
	)
	if s.cfg.WorkspaceMoveFunc != nil {
		remaining, err = s.cfg.WorkspaceMoveFunc(r.Context(), target, func(ev map[string]any) {
			_ = sw.Emit(ev)
		})
		if err == nil && target.ControlID == "" && target.Folder != "" {
			newWorkspaceDir = filepath.Clean(target.Folder)
		}
	} else {
		newWorkspaceDir, remaining, err = s.defaultMoveWorkspace(r.Context(), snap.bundleRoot, snap.manifest, target, func(ev map[string]any) {
			_ = sw.Emit(ev)
		})
	}
	if err != nil {
		_ = sw.EmitTerminal(map[string]any{"type": "error", "error": err.Error()})
		return
	}

	// Stop any running managed job server and invalidate the old proxy snapshot BEFORE committing
	// the new workspace location and emitting completion.
	if jm := s.currentJobManager(); jm != nil {
		if jm.ActiveAddress() != nil {
			stopCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			_ = jm.Stop(stopCtx, nil)
			cancel()
		}
		if newWorkspaceDir != "" {
			jm.UpdateUsersWorkspace(newWorkspaceDir)
		}
	}
	_, _ = s.updateWorkspaceManaged(nil, "", false, true)

	// Atomically update workspace path, config path, workspaceMoveRevision, and bundleGeneration
	// BEFORE emitting completion.
	s.bundleMu.Lock()
	if newWorkspaceDir != "" {
		s.workspaceDir = newWorkspaceDir
		if s.configFilePath != "" && oldWS != "" && isSameOrInsidePath(oldWS, s.configFilePath) {
			s.configFilePath = relocatePathPrefix(s.configFilePath, oldWS, newWorkspaceDir)
		}
	}
	s.workspaceMoveRevision = fmt.Sprintf("rev-%d", time.Now().UnixNano())
	s.bundleGeneration++
	rev := s.workspaceMoveRevision
	gen := s.bundleGeneration
	s.bundleMu.Unlock()

	complete := map[string]any{
		"type":                  "complete",
		"workspaceMoveRevision": rev,
		"bundleGeneration":      gen,
	}
	if newWorkspaceDir != "" {
		complete["workspacePath"] = newWorkspaceDir
	}
	if remaining != "" {
		complete["remainingSource"] = remaining
	}
	_ = sw.EmitTerminal(complete)
}
