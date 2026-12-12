package server

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

var (
	nextSettingsTables = map[string]string{
		"working_copies":          "storage",
		"working_copy_dir":        "storage",
		"working_copy_max_size":   "storage",
		"working_copy_idle_hours": "storage",
		"allow_removals":          "server",
	}

	nextEditableSettings = map[string]struct{}{
		"output_directory":             {},
		"temp_directory":               {},
		"mygenomes_library":            {},
		"reference_library":            {},
		"reference_genome_library":     {},
		"log_dir":                      {},
		"atomic_outputs":               {},
		"keep_awake":                   {},
		"server_max_jobs":              {},
		"server_job_history_min_jobs":  {},
		"server_job_history_max_bytes": {},
		"working_copies":               {},
		"working_copy_dir":             {},
		"working_copy_max_size":        {},
		"working_copy_idle_hours":      {},
		"allow_removals":               {},
	}

	nextDefaultSettings = map[string]any{
		"server_max_jobs":              int64(1),
		"server_job_history_min_jobs":  int64(100),
		"server_job_history_max_bytes": int64(64 << 20),
		"working_copies":               "auto",
		"working_copy_dir":             "",
		"working_copy_max_size":        int64(250),
		"working_copy_idle_hours":      int64(24),
		"allow_removals":               false,
	}

	movableFolderKeys = []string{
		"output_directory",
		"temp_directory",
		"mygenomes_library",
		"reference_library",
		"reference_genome_library",
		"log_dir",
	}
)

func (s *Server) openerOptions() opener.Options {
	opts := opener.Options{
		Launcher: s.cfg.OpenerLauncher,
	}
	if s.cfg.BundleRoot != "" {
		opts.Dir = s.cfg.BundleRoot
	}
	return opts
}

// RememberResultPaths registers file paths authorized for POST /api/result/open.
func (s *Server) RememberResultPaths(baseDir string, paths ...string) {
	s.resultPaths.Remember(baseDir, paths...)
}

func (s *Server) activeConfigFilePath() string {
	if s.cfg.ConfigFilePath != "" {
		return s.cfg.ConfigFilePath
	}
	if s.cfg.WorkspaceDir != "" {
		return filepath.Join(s.cfg.WorkspaceDir, "config.toml")
	}
	return ""
}

func (s *Server) activeWorkspaceDir() string {
	if s.cfg.WorkspaceDir != "" {
		return s.cfg.WorkspaceDir
	}
	if s.cfg.ConfigFilePath != "" {
		return filepath.Dir(s.cfg.ConfigFilePath)
	}
	return ""
}

type resultOpenRequest struct {
	Path   string `json:"path"`
	Reveal bool   `json:"reveal"`
}

func (s *Server) handleResultOpen(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var body resultOpenRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if strings.TrimSpace(body.Path) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty path.", Code: "usage"}, false)
		return
	}
	baseDir := s.cfg.BundleRoot
	if baseDir == "" {
		baseDir = s.activeWorkspaceDir()
	}
	err := s.resultPaths.OpenAuthorized(r.Context(), body.Path, body.Reveal, baseDir, s.openerOptions())
	if err != nil {
		switch {
		case errors.Is(err, opener.ErrPathNotAuthorized), errors.Is(err, opener.ErrInvalidPath):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Only files listed in an action's result can be opened.", Code: "forbidden"}, false)
		case errors.Is(err, os.ErrNotExist):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: fmt.Sprintf("File not found: %s", body.Path), Code: "not_found"}, false)
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: fmt.Sprintf("Could not open result path: %v", err)}, false)
		}
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleOpenBundleWorkspace(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	target := s.cfg.BundleRoot
	if target == "" {
		target = s.activeWorkspaceDir()
	}
	if target == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle workspace is not configured.", Code: "workspace_unavailable"}, false)
		return
	}
	if err := opener.OpenPath(r.Context(), target, false, s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open the bundle workspace."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleNextSettings(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	hostName, _ := os.Hostname()
	if info.remoteSession != nil {
		if s.isRemoteAccessSuppressed() {
			writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
			return
		}
		payload := map[string]any{
			"path":            "",
			"target":          "",
			"values":          map[string]any{"keep_awake": false},
			"workspace":       "",
			"bundleWorkspace": "",
			"hostName":        hostName,
			"remote":          true,
			"remoteSession":   *info.remoteSession,
			"ui":              "next",
			"network": map[string]any{
				"consent":           "deferred",
				"mode":              "off",
				"detectedCost":      "unknown",
				"allowUpdateChecks": false,
			},
		}
		if s.cfg.AppVersion != "" {
			payload["appVersion"] = s.cfg.AppVersion
		}
		if s.cfg.CLIVersion != "" {
			payload["cliVersion"] = s.cfg.CLIVersion
		}
		writeJSON(w, http.StatusOK, payload)
		return
	}

	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}

	cfgPath := s.activeConfigFilePath()
	target := ""
	if cfgPath != "" {
		if t, err := auth.RealPathAllowingMissing(cfgPath); err == nil {
			target = t
		} else {
			target = cfgPath
		}
	}
	doc, err := readConfigTOMLDoc(target)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read settings file.", Code: "config_read_failed"}, false)
		return
	}
	values := extractEditableSettings(doc)
	allowedRoots := extractAllowedRoots(doc)
	workspace := s.activeWorkspaceDir()

	appSettings := s.readAppSettingsMap()
	uiVal := "classic"
	if savedUI, _ := appSettings["ui"].(string); savedUI == "next" {
		uiVal = "next"
	} else if s.preferNextUI() {
		uiVal = "next"
	}

	consent, _ := appSettings["networkConsent"].(string)
	if consent != "accepted" && consent != "deferred" {
		consent = "pending"
	}
	netMode, _ := appSettings["networkMode"].(string)
	if netMode != "off" && netMode != "low" && netMode != "full" && netMode != "automatic" {
		netMode = "automatic"
	}
	allowUpdates := true
	if pm, ok := appSettings["privacyMode"].(bool); ok && pm {
		allowUpdates = false
	} else if cu, ok := appSettings["checkForUpdatesAtLaunch"].(bool); ok {
		allowUpdates = cu
	}

	payload := map[string]any{
		"path":              cfgPath,
		"target":            target,
		"displayPath":       cfgPath,
		"values":            values,
		"workspace":         workspace,
		"workspaceLabel":    workspace,
		"bundleWorkspace":   s.cfg.BundleRoot,
		"allowedRoots":      allowedRoots,
		"allowedRootLabels": allowedRoots,
		"hostName":          hostName,
		"remote":            false,
		"ui":                uiVal,
		"network": map[string]any{
			"consent":           consent,
			"mode":              netMode,
			"detectedCost":      "unknown",
			"allowUpdateChecks": allowUpdates,
		},
	}
	if freeBytes, ok := freeDiskBytes(workspace); ok {
		payload["workspaceFreeBytes"] = freeBytes
	}
	if s.cfg.AppVersion != "" {
		payload["appVersion"] = s.cfg.AppVersion
	}
	if s.cfg.CLIVersion != "" {
		payload["cliVersion"] = s.cfg.CLIVersion
	}
	writeJSON(w, http.StatusOK, payload)
}

func (s *Server) handleNextSettingsSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var body struct {
		Path     string         `json:"path"`
		Target   string         `json:"target"`
		Values   map[string]any `json:"values"`
		Expected map[string]any `json:"expected,omitempty"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Values == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid settings", Code: "usage"}, false)
		return
	}
	for k, v := range body.Values {
		if _, ok := nextEditableSettings[k]; !ok || !validSettingValue(k, v) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid settings", Code: "usage"}, false)
			return
		}
	}

	cfgPath := s.activeConfigFilePath()
	if cfgPath == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Settings file is not configured.", Code: "config_unavailable"}, false)
		return
	}
	expectedTarget, err := auth.RealPathAllowingMissing(cfgPath)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not resolve settings file."}, false)
		return
	}
	if body.Path != cfgPath || body.Target != expectedTarget {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The active settings file has changed", Code: "stale_settings"}, false)
		return
	}

	var updatedValues map[string]any
	err = auth.WithSettingsFileLock(cfgPath, func(lockedTarget string) error {
		if lockedTarget != expectedTarget {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "The active settings file has changed", Code: "stale_settings"}
		}
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config.toml.", Code: "config_read_failed"}
		}
		if len(body.Expected) > 0 {
			current := extractEditableSettings(doc)
			for k, expVal := range body.Expected {
				if _, updating := body.Values[k]; !updating || !settingValuesEqual(current[k], expVal) {
					return &auth.HTTPError{Status: http.StatusConflict, Message: "workspaceMoveStale", Code: "workspaceMoveStale"}
				}
			}
		}
		for k, v := range body.Values {
			normalized := normalizeSettingValueForTOML(k, v)
			if tableName, inTable := nextSettingsTables[k]; inTable {
				tbl, _ := doc[tableName].(map[string]any)
				if tbl == nil {
					tbl = make(map[string]any)
					doc[tableName] = tbl
				}
				tbl[k] = normalized
			} else {
				doc[k] = normalized
			}
		}
		if len(body.Values) > 0 {
			if werr := writeConfigTOMLDocAtomically(lockedTarget, doc); werr != nil {
				return werr
			}
		}
		updatedValues = extractEditableSettings(doc)
		return nil
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"values": updatedValues})
}

func (s *Server) handleNextAllowedRoots(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var body struct {
		Path                   string   `json:"path"`
		Target                 string   `json:"target"`
		Action                 string   `json:"action"`
		Expected               []string `json:"expected"`
		Folder                 string   `json:"folder"`
		ConfirmedCanonicalPath string   `json:"confirmedCanonicalPath"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	cfgPath := s.activeConfigFilePath()
	if cfgPath == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "allowedRootsUnavailable", Code: "allowedRootsUnavailable"}, false)
		return
	}
	expectedTarget, err := auth.RealPathAllowingMissing(cfgPath)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not resolve settings file."}, false)
		return
	}
	if body.Path != cfgPath || body.Target != expectedTarget {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "The active settings file has changed", Code: "stale_settings"}, false)
		return
	}

	if body.Action == "apply" {
		doc, rerr := readConfigTOMLDoc(expectedTarget)
		if rerr != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read settings file."}, false)
			return
		}
		roots := extractAllowedRoots(doc)
		writeJSON(w, http.StatusOK, map[string]any{
			"allowedRoots":      roots,
			"allowedRootLabels": roots,
		})
		return
	}

	if (body.Action != "add" && body.Action != "remove") || body.Expected == nil || body.Folder == "" ||
		(body.Action == "add" && body.ConfirmedCanonicalPath == "") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidRootChange", Code: "invalidRootChange"}, false)
		return
	}

	var updatedRoots []string
	err = auth.WithSettingsFileLock(cfgPath, func(lockedTarget string) error {
		if lockedTarget != expectedTarget {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "The active settings file has changed", Code: "stale_settings"}
		}
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config.toml."}
		}
		current := extractAllowedRoots(doc)
		if len(current) != len(body.Expected) {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "allowedRootsChanged", Code: "allowedRootsChanged"}
		}
		for i := range current {
			if current[i] != body.Expected[i] {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "allowedRootsChanged", Code: "allowedRootsChanged"}
			}
		}

		var next []string
		changed := false
		if body.Action == "add" {
			resolved, cerr := canonicalAllowedFolder(body.Folder)
			if cerr != nil {
				return cerr
			}
			if resolved != body.ConfirmedCanonicalPath {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "invalidAllowedRoot", Code: "invalidAllowedRoot"}
			}
			duplicate := false
			for _, existing := range current {
				if rel, rerr := filepath.Rel(existing, resolved); rerr == nil && (rel == "." || rel == "") {
					duplicate = true
					break
				}
			}
			if duplicate {
				updatedRoots = current
				return nil
			}
			next = append(append([]string{}, current...), resolved)
			changed = true
		} else {
			next = make([]string, 0, len(current))
			for _, existing := range current {
				if existing == body.Folder {
					changed = true
					continue
				}
				next = append(next, existing)
			}
			if !changed {
				updatedRoots = current
				return nil
			}
		}

		doc["server_allowed_paths"] = next
		if werr := writeConfigTOMLDocAtomically(lockedTarget, doc); werr != nil {
			return werr
		}
		updatedRoots = next
		return nil
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"allowedRoots":      updatedRoots,
		"allowedRootLabels": updatedRoots,
	})
}

func canonicalAllowedFolder(folder string) (string, error) {
	if !isLocalAbsolutePath(folder) {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidAllowedRoot", Code: "invalidAllowedRoot"}
	}
	var resolved string
	var isDir bool
	_ = dataless.WithoutRecall(func() error {
		c, err := filepath.EvalSymlinks(folder)
		if err != nil {
			return nil
		}
		info, err := os.Stat(c)
		if err != nil || !info.IsDir() {
			return nil
		}
		resolved = c
		isDir = true
		return nil
	})
	if !isDir || resolved == "" || !isLocalAbsolutePath(resolved) {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidAllowedRoot", Code: "invalidAllowedRoot"}
	}
	// Refuse filesystem root (e.g. "/" or "C:\").
	if filepath.Dir(resolved) == resolved {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidAllowedRoot", Code: "invalidAllowedRoot"}
	}
	return resolved, nil
}

func (s *Server) handleNextTools(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var body struct {
		Diagnostics bool `json:"diagnostics"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if s.cfg.ToolsInventoryProvider != nil {
		inv, err := s.cfg.ToolsInventoryProvider(r.Context(), body.Diagnostics)
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		if body.Diagnostics {
			enrichToolsWithProvenance(inv)
		}
		writeJSON(w, http.StatusOK, inv)
		return
	}

	// Fallback: query upstream /v1/system for tool info if available.
	var sys map[string]any
	if herr := s.readUpstreamJSON(r.Context(), "/v1/system", "", &sys); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Diagnostics {
		enrichToolsWithProvenance(sys)
	}
	writeJSON(w, http.StatusOK, sys)
}

func enrichToolsWithProvenance(inventory map[string]any) {
	rawTools, ok := inventory["tools"].([]any)
	if !ok {
		return
	}
	names := make([]string, 0, len(rawTools))
	for _, item := range rawTools {
		if m, ok := item.(map[string]any); ok {
			if name, ok := m["name"].(string); ok && name != "" {
				names = append(names, name)
			}
		}
	}
	provMap := classic.ToolsProvenance(names)["tools"].(map[string]any)
	enriched := make([]any, len(rawTools))
	for i, item := range rawTools {
		if m, ok := item.(map[string]any); ok {
			cp := make(map[string]any, len(m)+1)
			for k, v := range m {
				cp[k] = v
			}
			if name, ok := m["name"].(string); ok {
				if p, exists := provMap[name]; exists {
					cp["provenance"] = p
				}
			}
			enriched[i] = cp
		} else {
			enriched[i] = item
		}
	}
	inventory["tools"] = enriched
}

func (s *Server) handleUIPreference(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var body struct {
		UI string `json:"ui"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.UI != "classic" && body.UI != "next" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected 'classic' or 'next' for ui.", Code: "usage"}, false)
		return
	}
	if err := s.updateAppSettingsMap(func(m map[string]any) {
		m["ui"] = body.UI
	}); err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ui": body.UI})
}

type storageUsageEntry struct {
	Path  string `json:"path"`
	Bytes int64  `json:"bytes"`
}

type storageSummaryResponse struct {
	AppData   storageUsageEntry            `json:"appData"`
	Runtime   storageUsageEntry            `json:"runtime"`
	Workspace storageUsageEntry            `json:"workspace"`
	Folders   map[string]storageUsageEntry `json:"folders"`
	Total     int64                        `json:"totalBytes"`
}

func (s *Server) computeStorageSummary() storageSummaryResponse {
	appSupport := s.cfg.AppSupportDir
	workspace := s.activeWorkspaceDir()
	runtimeRoot := ""
	if appDir := strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")); appDir != "" {
		runtimeRoot = filepath.Join(appDir, ".pixi")
	} else if appSupport != "" {
		runtimeRoot = filepath.Join(appSupport, "runtime")
	}

	appCanon := classic.CanonicalPath(appSupport)
	runtimeCanon := classic.CanonicalPath(runtimeRoot)
	workspaceCanon := classic.CanonicalPath(workspace)

	samePath := func(a, b string) bool {
		return a != "" && b != "" && classic.PathContains(a, b) && classic.PathContains(b, a)
	}

	appDataExcludes := make([]string, 0, 2)
	if runtimeCanon != "" && !samePath(runtimeCanon, appCanon) {
		appDataExcludes = append(appDataExcludes, runtimeCanon)
	}
	if workspaceCanon != "" && !samePath(workspaceCanon, appCanon) {
		appDataExcludes = append(appDataExcludes, workspaceCanon)
	}
	runtimeExcludes := make([]string, 0, 1)
	if workspaceCanon != "" && !samePath(runtimeCanon, workspaceCanon) {
		runtimeExcludes = append(runtimeExcludes, workspaceCanon)
	}

	seen := make(map[string]struct{})
	appDataBytes := classic.RecursiveDirectoryBytes(appCanon, &classic.DiskUsageOptions{ExcludePaths: appDataExcludes, SeenInodes: seen})
	runtimeBytes := classic.RecursiveDirectoryBytes(runtimeCanon, &classic.DiskUsageOptions{ExcludePaths: runtimeExcludes, SeenInodes: seen})
	workspaceBytes := classic.RecursiveDirectoryBytes(workspaceCanon, &classic.DiskUsageOptions{SeenInodes: seen})

	// Resolve movable folders from config.toml strictly (never arbitrary client paths).
	movable := s.resolveMovableFolders()
	type folderItem struct {
		key      string
		resolved string
		canon    string
	}
	items := make([]folderItem, 0, len(movable))
	for _, k := range movableFolderKeys {
		if p, ok := movable[k]; ok && p != "" {
			items = append(items, folderItem{key: k, resolved: p, canon: classic.CanonicalPath(p)})
		}
	}

	folders := make(map[string]storageUsageEntry, len(items))
	var externalBytes int64
	for _, item := range items {
		nested := make([]string, 0)
		for _, other := range items {
			if other.canon != "" && !samePath(item.canon, other.canon) && classic.PathContains(item.canon, other.canon) {
				nested = append(nested, other.canon)
			}
		}
		b := classic.RecursiveDirectoryBytes(item.canon, &classic.DiskUsageOptions{ExcludePaths: nested})
		folders[item.key] = storageUsageEntry{Path: item.resolved, Bytes: b}
		insideCore := (appCanon != "" && classic.PathContains(appCanon, item.canon)) ||
			(runtimeCanon != "" && classic.PathContains(runtimeCanon, item.canon)) ||
			(workspaceCanon != "" && classic.PathContains(workspaceCanon, item.canon))
		if !insideCore {
			externalBytes += b
		}
	}

	return storageSummaryResponse{
		AppData:   storageUsageEntry{Path: appSupport, Bytes: appDataBytes},
		Runtime:   storageUsageEntry{Path: runtimeRoot, Bytes: runtimeBytes},
		Workspace: storageUsageEntry{Path: workspace, Bytes: workspaceBytes},
		Folders:   folders,
		Total:     appDataBytes + runtimeBytes + workspaceBytes + externalBytes,
	}
}

func (s *Server) resolveMovableFolders() map[string]string {
	out := make(map[string]string)
	cfgPath := s.activeConfigFilePath()
	if cfgPath == "" {
		return out
	}
	target, err := auth.RealPathAllowingMissing(cfgPath)
	if err != nil {
		target = cfgPath
	}
	doc, err := readConfigTOMLDoc(target)
	if err != nil {
		return out
	}
	for _, k := range movableFolderKeys {
		if raw, ok := doc[k].(string); ok && strings.TrimSpace(raw) != "" {
			p := strings.TrimSpace(raw)
			if strings.HasPrefix(p, "~/") || strings.HasPrefix(p, "~\\") || p == "~" {
				if home, herr := os.UserHomeDir(); herr == nil {
					p = filepath.Join(home, strings.TrimPrefix(strings.TrimPrefix(p, "~"), string(filepath.Separator)))
				}
			}
			if abs, aerr := filepath.Abs(p); aerr == nil {
				out[k] = abs
			}
		}
	}
	return out
}

func (s *Server) handleStorageSummary(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	writeJSON(w, http.StatusOK, s.computeStorageSummary())
}

func (s *Server) handleNextStorage(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !auth.IsLocalDesktopRequest(r, info.listenPort) || !info.desktopAuthenticated {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This action is only available on this computer.", Code: "desktop_only"}, false)
		return
	}
	var body struct {
		Usage     bool    `json:"usage"`
		Candidate *string `json:"candidate"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Usage {
		summary := s.computeStorageSummary()
		bytesMap := map[string]int64{
			"workspace": summary.Workspace.Bytes,
		}
		for k, v := range summary.Folders {
			bytesMap[k] = v.Bytes
		}
		writeJSON(w, http.StatusOK, map[string]any{"bytes": bytesMap})
		return
	}

	type entry struct {
		key  string
		path string
	}
	var entries []entry
	if body.Candidate != nil {
		cand := *body.Candidate
		if !isLocalAbsolutePath(cand) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid storage path.", Code: "usage"}, false)
			return
		}
		entries = []entry{{key: "candidate", path: cand}}
	} else {
		if ws := s.activeWorkspaceDir(); ws != "" {
			entries = append(entries, entry{key: "workspace", path: ws})
		}
		movable := s.resolveMovableFolders()
		for _, k := range movableFolderKeys {
			if p, ok := movable[k]; ok {
				entries = append(entries, entry{key: k, path: p})
			}
		}
	}

	if s.cfg.StorageClassifier == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "localDiagnosticUnavailable"}, false)
		return
	}

	paths := make([]string, len(entries))
	for i, e := range entries {
		paths[i] = e.path
	}
	results, err := s.cfg.StorageClassifier(r.Context(), paths)
	if err != nil || len(results) != len(entries) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "localDiagnosticUnavailable"}, false)
		return
	}
	placement := make(map[string]any, len(entries))
	for i, e := range entries {
		kind := results[i]
		if kind != "" && kind != "cloud" && kind != "network" {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "localDiagnosticUnavailable", Code: "localDiagnosticUnavailable"}, false)
			return
		}
		if kind == "" {
			placement[e.key] = nil
		} else {
			placement[e.key] = kind
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"placement": placement})
}

// Config & app-settings helpers.

func readConfigTOMLDoc(filePath string) (map[string]any, error) {
	doc := make(map[string]any)
	if filePath == "" {
		return doc, nil
	}
	raw, err := os.ReadFile(filePath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return doc, nil
		}
		return nil, err
	}
	if strings.TrimSpace(string(raw)) == "" {
		return doc, nil
	}
	if err := toml.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	return doc, nil
}

func writeConfigTOMLDocAtomically(target string, doc map[string]any) error {
	encoded, err := toml.Marshal(doc)
	if err != nil {
		return fmt.Errorf("encode config.toml: %w", err)
	}
	var mode os.FileMode = 0o600
	if info, serr := os.Stat(target); serr == nil && info.Mode().Perm() != 0 {
		mode = info.Mode().Perm()
	}
	if remoteTbl, ok := doc["remote_access"].(map[string]any); ok {
		if enabled, _ := remoteTbl["enabled"].(bool); enabled && runtime.GOOS != "windows" {
			mode = 0o600
		}
	}
	return writeFileAtomic(target, encoded, mode)
}

func extractEditableSettings(doc map[string]any) map[string]any {
	values := make(map[string]any, len(nextEditableSettings))
	for k, def := range nextDefaultSettings {
		values[k] = def
	}
	for k := range nextEditableSettings {
		if tableName, inTable := nextSettingsTables[k]; inTable {
			if tbl, ok := doc[tableName].(map[string]any); ok {
				if v, exists := tbl[k]; exists {
					values[k] = v
				}
			}
		} else if v, exists := doc[k]; exists {
			values[k] = v
		}
	}
	return values
}

func extractAllowedRoots(doc map[string]any) []string {
	raw, ok := doc["server_allowed_paths"]
	if !ok || raw == nil {
		return []string{}
	}
	switch v := raw.(type) {
	case string:
		if v == "" {
			return []string{}
		}
		return []string{v}
	case []any:
		out := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok && s != "" {
				out = append(out, s)
			}
		}
		return out
	case []string:
		out := make([]string, 0, len(v))
		for _, s := range v {
			if s != "" {
				out = append(out, s)
			}
		}
		return out
	default:
		return []string{}
	}
}

func validSettingValue(key string, value any) bool {
	switch key {
	case "keep_awake", "atomic_outputs", "allow_removals":
		_, ok := value.(bool)
		return ok
	case "server_max_jobs":
		f, ok := value.(float64)
		return ok && !math.IsNaN(f) && !math.IsInf(f, 0) && math.Trunc(f) == f && f >= 1 && f <= 9007199254740991
	case "server_job_history_min_jobs", "server_job_history_max_bytes":
		f, ok := value.(float64)
		return ok && !math.IsNaN(f) && !math.IsInf(f, 0) && math.Trunc(f) == f && f >= 0 && f <= 9007199254740991
	case "working_copies":
		s, ok := value.(string)
		return ok && (s == "auto" || s == "always" || s == "never")
	case "working_copy_max_size", "working_copy_idle_hours":
		f, ok := value.(float64)
		return ok && !math.IsNaN(f) && !math.IsInf(f, 0) && f >= 0
	default:
		s, ok := value.(string)
		return ok && !strings.ContainsRune(s, 0)
	}
}

func normalizeSettingValueForTOML(key string, value any) any {
	switch key {
	case "server_max_jobs", "server_job_history_min_jobs", "server_job_history_max_bytes":
		if f, ok := value.(float64); ok {
			return int64(f)
		}
	case "working_copy_max_size", "working_copy_idle_hours":
		if f, ok := value.(float64); ok && math.Trunc(f) == f {
			return int64(f)
		}
	}
	return value
}

func settingValuesEqual(current, expected any) bool {
	switch c := current.(type) {
	case int64:
		if e, ok := expected.(float64); ok {
			return float64(c) == e
		}
	case float64:
		if e, ok := expected.(float64); ok {
			return c == e
		}
	}
	return current == expected
}

func (s *Server) readAppSettingsMap() map[string]any {
	if s.cfg.AppSettingsFilePath == "" {
		s.appSettingsMu.RLock()
		defer s.appSettingsMu.RUnlock()
		cp := make(map[string]any, len(s.inMemoryAppSettings))
		for k, v := range s.inMemoryAppSettings {
			cp[k] = v
		}
		return cp
	}
	raw, err := os.ReadFile(s.cfg.AppSettingsFilePath)
	if err != nil {
		return map[string]any{}
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil || doc == nil {
		return map[string]any{}
	}
	return doc
}

func (s *Server) updateAppSettingsMap(mutate func(m map[string]any)) error {
	if s.cfg.AppSettingsFilePath == "" {
		s.appSettingsMu.Lock()
		if s.inMemoryAppSettings == nil {
			s.inMemoryAppSettings = make(map[string]any)
		}
		mutate(s.inMemoryAppSettings)
		s.appSettingsMu.Unlock()
		return nil
	}
	return auth.WithSettingsFileLock(s.cfg.AppSettingsFilePath, func(target string) error {
		doc := make(map[string]any)
		if raw, err := os.ReadFile(target); err == nil && len(strings.TrimSpace(string(raw))) > 0 {
			_ = json.Unmarshal(raw, &doc)
		}
		mutate(doc)
		encoded, err := json.MarshalIndent(doc, "", "  ")
		if err != nil {
			return err
		}
		return writeFileAtomic(target, append(encoded, '\n'), 0o600)
	})
}

func writeFileAtomic(target string, data []byte, mode os.FileMode) error {
	dir := filepath.Dir(target)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	var suffix [6]byte
	if _, err := rand.Read(suffix[:]); err != nil {
		return err
	}
	tmp := fmt.Sprintf("%s.%d.%s.tmp", target, os.Getpid(), hex.EncodeToString(suffix[:]))
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	writeErr := func() error {
		if _, err := f.Write(data); err != nil {
			return err
		}
		if err := f.Sync(); err != nil {
			return err
		}
		return f.Close()
	}()
	if writeErr != nil {
		_ = f.Close()
		_ = os.Remove(tmp)
		return writeErr
	}
	if err := os.Rename(tmp, target); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}
