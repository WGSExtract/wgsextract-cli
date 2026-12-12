package server

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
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

	bundleRoot, manifest, _, herr := s.snapshotBundleForRequest()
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
		net := s.readNetworkSettingsPayload()
		eff, _ := net["effectiveMode"].(string)
		consent, _ := net["consent"].(string)
		mode, _ := net["mode"].(string)
		if body.Automatic {
			if consent != "accepted" || eff == "off" || eff == "low" {
				return &auth.HTTPError{Status: http.StatusForbidden, Message: "Setup downloads are not allowed by the Network mode setting.", Code: "network_forbidden"}
			}
		} else {
			// Explicit user-initiated setup is allowed when mode != "off", and low mode requires allowLargeDownload confirmation.
			if mode == "off" || (eff == "low" && !confirmedLargeDownload) {
				return &auth.HTTPError{Status: http.StatusForbidden, Message: "Setup downloads are not allowed by the Network mode setting.", Code: "network_forbidden"}
			}
		}
		return nil
	}

	if herr := checkSetupNetwork(); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	sw := newEventStreamWriter(w, r)
	sw.Start()
	defer sw.Close()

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
		summary, err = runner.RunSetup(r.Context(), manifest, bundleRoot, s.pm, func(ev runner.SetupEvent) {
			_ = sw.Emit(ev)
		}, runOpts)
	} else {
		summary, err = runner.RunUninstall(r.Context(), manifest, bundleRoot, s.pm, func(ev runner.SetupEvent) {
			_ = sw.Emit(ev)
		}, runOpts)
	}

	if err != nil {
		_ = sw.Emit(map[string]any{
			"type": "complete",
			"result": map[string]any{
				"status":  "failed",
				"results": []any{},
				"error":   err.Error(),
			},
		})
		return
	}

	if isSetup && body.PersistResult && r.Context().Err() == nil {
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
			_, _ = s.saveBundleStatePatch(bundleRoot, map[string]any{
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
	_, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if manifest.Setup == nil || manifest.Setup.ProblemReport == nil || strings.TrimSpace(manifest.Setup.ProblemReport.URL) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This app has no place to report setup problems.", Code: "not_found"}, false)
		return
	}
	u, err := url.Parse(manifest.Setup.ProblemReport.URL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Invalid problem report URL.", Code: "not_found"}, false)
		return
	}
	q := u.Query()
	if strings.TrimSpace(body.Title) != "" {
		q.Set("title", strings.TrimSpace(body.Title))
	}
	field := manifest.Setup.ProblemReport.Field
	if field == "" {
		field = "body"
	}
	diagLines := []string{
		fmt.Sprintf("OS: %s/%s", runtime.GOOS, runtime.GOARCH),
	}
	if s.cfg.AppVersion != "" {
		diagLines = append(diagLines, "App version: "+s.cfg.AppVersion)
	}
	if manifest.Version != "" {
		diagLines = append(diagLines, "Bundle version: "+manifest.Version)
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
	bundleRoot, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if manifest.ID != "" && manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	s.bundleMu.RLock()
	rev := s.setupRevision
	s.bundleMu.RUnlock()

	var rawSteps []runner.SetupStep
	if manifest.Setup != nil {
		rawSteps = runner.SetupStepsForPlatform(manifest.Setup.Steps, "")
	}
	steps := make([]map[string]any, 0, len(rawSteps))
	for _, st := range rawSteps {
		steps = append(steps, map[string]any{
			"id":    st.ID,
			"label": st.Label,
		})
	}
	state := s.readBundleState(bundleRoot)
	var lastRun any
	if sr, ok := state["setupRun"].(map[string]any); ok && sr != nil {
		lastRun = sr["status"]
	}
	resp := map[string]any{
		"revision": rev,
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

	bundleRoot, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if manifest.ID != "" && manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	s.bundleMu.RLock()
	rev := s.setupRevision
	changing := s.setupContextChanging
	s.bundleMu.RUnlock()
	if changing || (body.SetupRevision != nil && *body.SetupRevision != rev) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}, false)
		return
	}

	if install {
		net := s.readNetworkSettingsPayload()
		mode, _ := net["mode"].(string)
		if !body.AllowDownload || mode == "off" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Tool downloads require confirmation and a Network mode other than Off.", Code: "network_forbidden"}, false)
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
	action, err := runner.ResolveActionReference(manifest, runner.ActionReference{
		PageID:    "tools",
		SectionID: "tool-management",
		ControlID: "tools",
		ActionID:  actionID,
	}, nil)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	sw := newEventStreamWriter(w, r)
	sw.Start()
	defer sw.Close()

	runErr := s.setupLocker.WithLock(bundleRoot, func() error {
		_, err := runner.RunAction(r.Context(), action, runner.CommandContext{
			BundleRootPath:     bundleRoot,
			UsersWorkspacePath: s.activeWorkspaceDir(),
			RowValues:          map[string]any{"tool": body.Tool},
		}, bundleRoot, s.pm, func(ev runner.ActionEvent) {
			_ = sw.Emit(ev)
		}, runner.ActionOptions{
			UsersWorkspace:   s.activeWorkspaceDir(),
			AppDataDir:       s.cfg.AppSupportDir,
			IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
		})
		return err
	})
	if runErr != nil {
		_ = sw.Emit(map[string]any{"type": "error", "error": runErr.Error()})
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
	if s.jobMgr != nil {
		logEntries = s.jobMgr.StartupLog()
	}
	writeJSON(w, http.StatusOK, map[string]any{"log": logEntries})
}

func (s *Server) handleWorkspaceMove(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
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

	if s.cfg.WorkspaceMoveFunc == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Workspace move is not configured.", Code: "workspace_move_unavailable"}, false)
		return
	}

	target := WorkspaceMoveTarget{
		Folder:    strings.TrimSpace(body.Folder),
		ControlID: body.ControlID,
		Key:       body.Key,
		Expected:  body.Expected,
	}

	sw := newEventStreamWriter(w, r)
	sw.Start()
	defer sw.Close()

	s.workspaceMoveMu.Lock()
	defer s.workspaceMoveMu.Unlock()

	remaining, err := s.cfg.WorkspaceMoveFunc(r.Context(), target, func(ev map[string]any) {
		_ = sw.Emit(ev)
	})
	if err != nil {
		_ = sw.Emit(map[string]any{"type": "error", "error": err.Error()})
		return
	}

	// Bump workspace move revision after a successful move.
	s.bundleMu.Lock()
	s.workspaceMoveRevision = fmt.Sprintf("rev-%d", time.Now().UnixNano())
	rev := s.workspaceMoveRevision
	s.bundleMu.Unlock()

	// If a managed job server is configured and running, stop it so the next request starts with the moved workspace.
	if s.jobMgr != nil && s.jobMgr.ActiveAddress() != nil {
		stopCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		_ = s.jobMgr.Stop(stopCtx, nil)
		cancel()
		_, _ = s.UpdateWorkspace(nil, "", true)
	}

	complete := map[string]any{
		"type":                  "complete",
		"workspaceMoveRevision": rev,
	}
	if remaining != "" {
		complete["remainingSource"] = remaining
	}
	_ = sw.Emit(complete)
}
