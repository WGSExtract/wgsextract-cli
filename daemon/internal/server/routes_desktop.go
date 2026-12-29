package server

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/atomicfile"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func parseCredentialFileMode(octal string) os.FileMode {
	parsed, err := strconv.ParseUint(octal, 8, 32)
	if err != nil {
		panic(fmt.Sprintf("invalid policy credential_file_mode_octal %q: %v", octal, err))
	}
	return os.FileMode(parsed)
}

var (
	defaultDesktopPolicy   = policy.Default()
	maxResultDocumentBytes = defaultDesktopPolicy.Limits.Queries.MaxResultDocumentBytes
	configCredentialMode   = parseCredentialFileMode(defaultDesktopPolicy.Limits.Auth.CredentialFileModeOctal)
)

var (
	nextSettingsTables = map[string]string{
		"working_copies":          "storage",
		"working_copy_dir":        "storage",
		"working_copy_max_size":   "storage",
		"working_copy_idle_hours": "storage",
	}

	nextEditableSettings = map[string]struct{}{
		"output_directory":             {},
		"temp_directory":               {},
		"mygenomes_library":            {},
		"reference_library":            {},
		"reference_genome_library":     {},
		"log_dir":                      {},
		"use_type":                     {},
		"atomic_outputs":               {},
		"keep_awake":                   {},
		"server_max_jobs":              {},
		"server_job_history_min_jobs":  {},
		"server_job_history_max_bytes": {},
		"working_copies":               {},
		"working_copy_dir":             {},
		"working_copy_max_size":        {},
		"working_copy_idle_hours":      {},
	}

	nextDefaultSettings = map[string]any{
		"use_type":                     string(defaultDesktopPolicy.DefaultUseType()),
		"atomic_outputs":               false,
		"keep_awake":                   false,
		"server_max_jobs":              int64(defaultDesktopPolicy.Limits.Jobs.ServerMaxJobs),
		"server_job_history_min_jobs":  int64(defaultDesktopPolicy.Limits.Jobs.HistoryMinJobs),
		"server_job_history_max_bytes": defaultDesktopPolicy.Limits.Jobs.HistoryMaxBytes,
		"working_copies":               "auto",
		"working_copy_dir":             "",
		"working_copy_max_size":        int64(defaultDesktopPolicy.Limits.Storage.WorkingCopyMaxSizeGiB),
		"working_copy_idle_hours":      int64(defaultDesktopPolicy.Limits.Storage.WorkingCopyIdleHours),
	}

	movableFolderKeys = []string{
		"output_directory",
		"temp_directory",
		"mygenomes_library",
		"reference_library",
		"reference_genome_library",
		"log_dir",
	}

	terminalJobStatuses = map[string]struct{}{
		"succeeded": {},
		"failed":    {},
		"cancelled": {},
		"canceled":  {},
	}
)

func (s *Server) openerOptions() opener.Options {
	opts := opener.Options{
		Launcher: s.cfg.OpenerLauncher,
	}
	if root := s.activeBundleRoot(); root != "" {
		opts.Dir = root
	}
	return opts
}

// RememberResultPaths registers file paths authorized for POST /api/result/open.
func (s *Server) RememberResultPaths(baseDir string, paths ...string) {
	s.resultPaths.Remember(baseDir, paths...)
}

// RememberResultDocument parses a trusted wgsextract.result/1 JSON document and registers
// its outputs and manifest path in the server's authorized ResultPaths set, matching
// resultDocumentPaths in gui/app/shared/result-document.ts.
func (s *Server) RememberResultDocument(raw []byte, baseDir string) error {
	var doc struct {
		Schema   string `json:"schema"`
		Status   string `json:"status"`
		Manifest string `json:"manifest"`
		Outputs  []struct {
			Path string `json:"path"`
		} `json:"outputs"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return err
	}
	if doc.Schema != "wgsextract.result/1" || doc.Status == "" {
		return errors.New("not a wgsextract.result/1 document")
	}
	paths := make([]string, 0, len(doc.Outputs)+1)
	for _, out := range doc.Outputs {
		if out.Path != "" {
			paths = append(paths, out.Path)
		}
	}
	if doc.Manifest != "" {
		paths = append(paths, doc.Manifest)
	}
	if len(paths) > 0 {
		s.resultPaths.Remember(baseDir, paths...)
	}
	return nil
}

func (s *Server) rememberJobSnapshotPaths(job *jobSnapshot) {
	if job == nil || job.Result == nil {
		return
	}
	baseDir := s.activeBundleRoot()
	if baseDir == "" {
		baseDir = s.activeWorkspaceDir()
	}
	paths := make([]string, 0, len(job.Result.Outputs)+1)
	for _, out := range job.Result.Outputs {
		if (out.Exists == nil || *out.Exists) && isLocalAbsolutePath(out.Path) {
			paths = append(paths, out.Path)
		}
		if out.CanonicalPath != nil && *out.CanonicalPath != "" && (out.Exists == nil || *out.Exists) && isLocalAbsolutePath(*out.CanonicalPath) {
			paths = append(paths, *out.CanonicalPath)
		}
	}
	if job.Result.Manifest != "" && isLocalAbsolutePath(job.Result.Manifest) {
		paths = append(paths, job.Result.Manifest)
	}
	if len(paths) > 0 {
		s.resultPaths.Remember(baseDir, paths...)
	}
}

// rememberTrustedJobResultJSON extracts output and manifest paths from trusted upstream
// /v1/jobs or /v1/jobs/{id} JSON responses so /api/result/open authorizes real action outputs.
func (s *Server) rememberTrustedJobResultJSON(raw []byte) {
	var list struct {
		Jobs []jobSnapshot `json:"jobs"`
	}
	if err := json.Unmarshal(raw, &list); err == nil && len(list.Jobs) > 0 {
		for i := range list.Jobs {
			s.rememberJobSnapshotPaths(&list.Jobs[i])
		}
		return
	}
	var single jobSnapshot
	if err := json.Unmarshal(raw, &single); err == nil && single.Result != nil {
		s.rememberJobSnapshotPaths(&single)
	}
}

// refreshLastResultDocuments reads trusted saved result documents from BundleRoot/.last-results/
// via a confined os.Root handle (never accepting client-supplied document paths).
func (s *Server) refreshLastResultDocuments() {
	bundleRoot := s.activeBundleRoot()
	if bundleRoot == "" {
		return
	}
	reader, err := confined.OpenRoot(bundleRoot)
	if err != nil {
		return
	}
	defer reader.Close()
	for _, rel := range []string{".last-results/last.json", ".last-results/last-failed.json"} {
		data, rerr := reader.ReadFile(rel, maxResultDocumentBytes)
		if rerr != nil {
			continue
		}
		_ = s.RememberResultDocument(data, bundleRoot)
	}
}

// ActiveConfigFilePath returns the currently active config.toml path (following workspace relocation).
func (s *Server) ActiveConfigFilePath() string {
	return s.activeConfigFilePath()
}

// ActiveWorkspaceDir returns the currently active users workspace directory (following workspace relocation).
func (s *Server) ActiveWorkspaceDir() string {
	return s.activeWorkspaceDir()
}

// DefaultUsersWorkspaceDir resolves the users workspace directory using the
// desktop location record (settings.json) and home fallback, matching Python's
// core/users_workspace.py:users_workspace().
func DefaultUsersWorkspaceDir(appSupportDir string) string {
	home, _ := os.UserHomeDir()
	fallback := ""
	if home != "" {
		fallback = filepath.Join(home, "wgs-extract")
	}

	var dirs []string
	seen := make(map[string]struct{}, 4)
	addDir := func(d string) {
		d = strings.TrimSpace(d)
		if d == "" {
			return
		}
		clean := filepath.Clean(d)
		if _, dup := seen[clean]; dup {
			return
		}
		seen[clean] = struct{}{}
		dirs = append(dirs, clean)
	}
	if envDir := strings.TrimSpace(os.Getenv("WGSEXTRACT_GUI_APP_DATA")); envDir != "" && filepath.IsAbs(envDir) {
		addDir(envDir)
	}
	if appSupportDir != "" {
		addDir(appSupportDir)
	}
	appBase := runner.ApplicationSupportDirectory()
	localWindows := ""
	if runtime.GOOS == "windows" {
		if local := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); local != "" && filepath.IsAbs(local) {
			localWindows = local
		}
	}
	for _, app := range []string{"WGSExtract-gui", "WGSExtract-gui-dev", "dev.guiforcli.web.embed.wgsextract"} {
		if localWindows != "" {
			addDir(filepath.Join(localWindows, app))
		}
		if appBase != "" {
			addDir(filepath.Join(appBase, app))
		}
	}
	if customName := strings.TrimSpace(os.Getenv("WGSEXTRACT_GUI_APP_DATA_NAME")); customName != "" {
		addDir(runner.AppSupportDirectory())
	}

	for _, dir := range dirs {
		raw, err := os.ReadFile(filepath.Join(dir, "settings.json"))
		if err != nil {
			continue
		}
		var doc map[string]any
		if err := json.Unmarshal(raw, &doc); err != nil || doc == nil {
			continue
		}
		for _, key := range []string{
			"usersWorkspaces",
			"bundleWorkspacesDirectory",
			"defaultUsersWorkspaceRoots",
			"defaultWorkspaceRoots",
		} {
			if key == "bundleWorkspacesDirectory" {
				if legacy, ok := doc[key].(string); ok && filepath.IsAbs(legacy) {
					return filepath.Join(legacy, "wgs-extract")
				}
				continue
			}
			if entries, ok := doc[key].(map[string]any); ok {
				if chosen, ok := entries["wgs-extract"].(string); ok && filepath.IsAbs(chosen) {
					return chosen
				}
			}
		}
		return fallback
	}
	return fallback
}

func (s *Server) resolveActiveConfigFilePath() (string, error) {
	s.bundleMu.RLock()
	cfgPath := s.configFilePath
	wsDir := s.workspaceDir
	s.bundleMu.RUnlock()
	if cfgPath != "" {
		return cfgPath, nil
	}
	if wsDir == "" {
		wsDir = DefaultUsersWorkspaceDir(s.cfg.AppSupportDir)
	}
	if wsDir != "" {
		wsCfg := filepath.Join(wsDir, "config.toml")
		info, err := os.Stat(wsCfg)
		if err == nil {
			if !info.IsDir() {
				return wsCfg, nil
			}
			return wsCfg, fmt.Errorf("config path %s is a directory", wsCfg)
		}
		if !errors.Is(err, os.ErrNotExist) {
			return wsCfg, err
		}
		if legacy := ActiveLegacyConfigPath(); legacy != "" {
			return legacy, nil
		}
		return wsCfg, nil
	}
	return "", nil
}

func (s *Server) activeConfigFilePath() string {
	path, _ := s.resolveActiveConfigFilePath()
	return path
}

func (s *Server) explicitConfigFilePath() string {
	if !s.cfg.ExplicitConfigFile {
		return ""
	}
	return s.activeConfigFilePath()
}

func (s *Server) effectiveConfigLayerPathsFor(primaryOverride string) []string {
	primary := strings.TrimSpace(primaryOverride)
	if primary == "" {
		primary = s.activeConfigFilePath()
	}
	if s.cfg.ExplicitConfigFile {
		if primary == "" {
			return nil
		}
		return []string{primary}
	}
	var layers []string
	seen := make(map[string]struct{}, 3)
	add := func(p string) {
		p = strings.TrimSpace(p)
		if p == "" {
			return
		}
		key := filepath.Clean(p)
		if resolved, err := auth.RealPathAllowingMissing(p); err == nil {
			key = filepath.Clean(resolved)
		}
		if _, dup := seen[key]; dup {
			return
		}
		seen[key] = struct{}{}
		layers = append(layers, p)
	}
	if machine := s.machineConfigFilePath(); machine != "" {
		add(machine)
	}
	target := primary
	if primary != "" {
		if resolved, err := auth.RealPathAllowingMissing(primary); err == nil {
			target = resolved
		}
	}
	if s.shouldLayerLegacyConfig(target) {
		if legacy := ActiveLegacyConfigPath(); legacy != "" {
			add(legacy)
		}
	}
	add(primary)
	return layers
}

func (s *Server) effectiveConfigLayerPaths() []string {
	return s.effectiveConfigLayerPathsFor("")
}

func (s *Server) activeWorkspaceDir() string {
	s.bundleMu.RLock()
	wsDir := s.workspaceDir
	cfgPath := s.configFilePath
	s.bundleMu.RUnlock()
	if wsDir != "" {
		return wsDir
	}
	if cfgPath != "" {
		return filepath.Dir(cfgPath)
	}
	return DefaultUsersWorkspaceDir(s.cfg.AppSupportDir)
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
	baseDir := s.activeBundleRoot()
	if baseDir == "" {
		baseDir = s.activeWorkspaceDir()
	}
	// Refresh trusted saved result documents from BundleRoot/.last-results/ before checking allow-list.
	s.refreshLastResultDocuments()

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
	target := s.activeBundleRoot()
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

type folderPermissionsResponse struct {
	AllowedRoots           []string `json:"allowedRoots"`
	AllowedRootLabels      []string `json:"allowedRootLabels"`
	AllowedRootsAccessOnly bool     `json:"allowedRootsAccessOnly"`
	RootsRestartRequired   bool     `json:"rootsRestartRequired"`
	RootsRestartFailed     bool     `json:"rootsRestartFailed,omitempty"`
}

func (s *Server) folderPermissionsPayload(roots []string, restartFailed bool, accessOnly ...bool) folderPermissionsResponse {
	s.restartStateMu.RLock()
	rootsReq := s.rootsRestartRequired
	s.restartStateMu.RUnlock()

	ao := false
	if len(accessOnly) > 0 {
		ao = accessOnly[0]
	} else if cfgPath := s.activeConfigFilePath(); cfgPath != "" {
		if target, err := auth.RealPathAllowingMissing(cfgPath); err == nil {
			if doc, derr := s.readEffectiveConfigTOMLDoc(target); derr == nil {
				ao = extractAllowedRootsAccessOnly(doc)
			}
		}
	}

	return folderPermissionsResponse{
		AllowedRoots:           roots,
		AllowedRootLabels:      roots,
		AllowedRootsAccessOnly: ao,
		RootsRestartRequired:   rootsReq,
		RootsRestartFailed:     restartFailed,
	}
}

func (s *Server) upstreamHasActiveJobs(ctx context.Context, ws workspaceSnapshot) (bool, error) {
	if ws.nativeJobs != nil {
		for _, summary := range ws.nativeJobs.Summaries("") {
			if _, terminal := terminalJobStatuses[string(summary.Status)]; !terminal {
				return true, nil
			}
		}
	}
	if ws.upstream == nil {
		return false, nil
	}
	checkCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	var listing struct {
		Jobs []any `json:"jobs"`
	}
	if herr := s.readUpstreamJSONWithSnapshot(checkCtx, ws, "/v1/jobs", "", &listing); herr != nil {
		return true, herr
	}
	if listing.Jobs == nil {
		return true, errors.New("invalid jobs listing response")
	}
	for _, raw := range listing.Jobs {
		jobMap, ok := raw.(map[string]any)
		if !ok {
			return true, nil
		}
		status, ok := jobMap["status"].(string)
		if !ok {
			return true, nil
		}
		if _, terminal := terminalJobStatuses[status]; !terminal {
			return true, nil
		}
	}
	return false, nil
}

// applyAllowedRoots implements the applied/deferred/failed restart contract so a removed folder is never
// reported as active before the running job server actually restarts with the updated config.
func (s *Server) applyAllowedRoots(ctx context.Context, capturedGen uint64, target string) string {
	s.jobRestartMu.Lock()
	defer s.jobRestartMu.Unlock()
	return s.applyAllowedRootsLocked(ctx, capturedGen, target)
}

func (s *Server) applyAllowedRootsLocked(ctx context.Context, capturedGen uint64, target string) string {
	isCurrent := func() bool {
		return s.isCurrentWorkspace(capturedGen)
	}
	markDeferred := func() string {
		s.restartStateMu.Lock()
		s.rootsRestartRequired = true
		s.restartStateMu.Unlock()
		return "deferred"
	}
	markFailed := func() string {
		s.restartStateMu.Lock()
		s.rootsRestartRequired = true
		s.rootsRestartFailed = true
		s.rootsUpstreamRestartFailed = true
		s.restartStateMu.Unlock()
		return "failed"
	}
	markConfigReadFailed := func() string {
		s.restartStateMu.Lock()
		s.rootsRestartRequired = true
		s.rootsRestartFailed = true
		s.restartStateMu.Unlock()
		return "failed"
	}
	markApplied := func(appliedGen uint64, destructive *bool) string {
		var effectiveDestructive *bool
		if destructive != nil {
			v := *destructive
			effectiveDestructive = &v
		}
		doc, rerr := s.readEffectiveConfigTOMLDoc(target)
		if rerr != nil {
			return markConfigReadFailed()
		}
		s.restartStateMu.Lock()
		s.rootsRestartRequired = false
		s.rootsRestartFailed = false
		s.rootsUpstreamRestartFailed = false
		if effectiveDestructive != nil {
			v := *effectiveDestructive
			s.activeDestructiveAllowed = &v
		}
		s.restartStateMu.Unlock()
		s.publishNativeAllowedRootsIfGen(appliedGen, extractAllowedRoots(doc))
		if effectiveDestructive != nil {
			s.publishNativeDestructiveIfGen(appliedGen, *effectiveDestructive)
		}
		return "applied"
	}

	if !isCurrent() {
		return markDeferred()
	}

	owner, leaseErr := s.acquireWorkspace()
	if leaseErr != nil {
		return markDeferred()
	}
	defer owner.Release()
	ws := owner.mustSnapshot()
	if ws.admissionGate != nil {
		if s.onRestartAdmissionWait != nil {
			s.onRestartAdmissionWait()
		}
		select {
		case ws.admissionGate <- struct{}{}:
			defer func() { <-ws.admissionGate }()
		case <-ctx.Done():
			return markDeferred()
		}
	}
	if !isCurrent() {
		return markDeferred()
	}

	lifecycle := s.cfg.JobServerLifecycle
	if ws.upstream == nil {
		if lifecycle != nil && lifecycle.Stop != nil {
			if err := lifecycle.Stop(ctx); err != nil {
				return markFailed()
			}
		}
		s.restartStateMu.RLock()
		prevUpstreamFailed := s.rootsUpstreamRestartFailed
		s.restartStateMu.RUnlock()
		if prevUpstreamFailed {
			if !isCurrent() {
				return markDeferred()
			}
			if lifecycle == nil || lifecycle.Start == nil {
				return markFailed()
			}
			newURL, newToken, destructive, err := lifecycle.Start(ctx)
			if err != nil || newURL == nil {
				return markFailed()
			}
			if newGen, swapped, err := s.swapWorkspaceIfGeneration(capturedGen, newURL, newToken, true); err != nil {
				return markFailed()
			} else if !swapped {
				return markDeferred()
			} else {
				capturedGen = newGen
			}
			return markApplied(capturedGen, &destructive)
		}
		return markApplied(capturedGen, nil)
	}

	// Active running job server: confirm it has no queued/running jobs before restarting.
	busy, err := s.upstreamHasActiveJobs(ctx, ws)
	if err != nil || busy {
		return markDeferred()
	}
	// Wait briefly for in-flight job-result readers on this server generation.
	if !s.waitForResultReaders(ctx, ws.generation, 2*time.Second) {
		return markDeferred()
	}
	if !isCurrent() {
		return markDeferred()
	}
	if lifecycle == nil || lifecycle.Stop == nil {
		// No lifecycle controller to restart the running job server: fail closed as deferred.
		return markDeferred()
	}

	if !isCurrent() {
		return markDeferred()
	}

	// Clear the active upstream BEFORE stopping so no new requests target the stopping
	// server and the managed exit callback does not double-bump workspace generation.
	stoppedGen, swapped, _ := s.swapWorkspaceIfGeneration(capturedGen, nil, "", true)
	if !swapped {
		return markDeferred()
	}
	capturedGen = stoppedGen

	if err := lifecycle.Stop(ctx); err != nil {
		return markFailed()
	}

	if lifecycle.Start == nil {
		return markFailed()
	}
	newURL, newToken, destructive, err := lifecycle.Start(ctx)
	if err != nil || newURL == nil {
		return markFailed()
	}
	if newGen, swapped, err := s.swapWorkspaceIfGeneration(capturedGen, newURL, newToken, true); err != nil {
		return markFailed()
	} else if !swapped {
		return markDeferred()
	} else {
		capturedGen = newGen
	}
	return markApplied(capturedGen, &destructive)
}

func (s *Server) nextSettingsLabels(ctx context.Context, acceptLanguage string) map[string]any {
	s.bundleMu.RLock()
	manifest := s.manifest
	bundleRoot := s.bundleRoot
	s.bundleMu.RUnlock()
	defaultCode, options := s.collectLocaleOptions(ctx, manifest, bundleRoot)
	locale := matchLocalizationCode(preferredLocalesFromHeader(acceptLanguage), options)
	if locale == "" {
		locale = defaultCode
	}
	table := s.loadStringTable(ctx, manifest, locale, bundleRoot)
	return localizationLabels(table)
}

func (s *Server) handleNextSettings(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	hostName, _ := os.Hostname()
	var (
		manifest   *runner.BundleManifest
		bundleRoot string
		bundleGen  int64
		setupRev   int64
		wsMoveRev  string
	)
	if snap, berr := s.snapshotBundleForRequest(r.Context(), nil); berr == nil {
		manifest = snap.manifest
		bundleRoot = snap.bundleRoot
		bundleGen = snap.generation
		setupRev = snap.setupRevision
		wsMoveRev = snap.moveRevision
	} else {
		s.bundleMu.RLock()
		manifest = s.manifest
		bundleRoot = s.bundleRoot
		bundleGen = s.bundleGeneration
		setupRev = s.setupRevision
		wsMoveRev = s.workspaceMoveRevision
		s.bundleMu.RUnlock()
	}
	labels := s.nextSettingsLabels(r.Context(), r.Header.Get("Accept-Language"))

	if info.remoteSession != nil {
		if s.isRemoteAccessSuppressed() {
			writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
			return
		}
		payload := map[string]any{
			"path":              "",
			"target":            "",
			"values":            map[string]any{"keep_awake": false},
			"workspace":         "",
			"bundleWorkspace":   "",
			"workingCopyLabels": labels["workingCopyStrings"],
			"hostName":          hostName,
			"remote":            true,
			"remoteSession":     *info.remoteSession,
			"ui":                "next",
			"network": map[string]any{
				"consent":           "deferred",
				"mode":              string(defaultDesktopPolicy.PrivacyRedaction.RemoteSession.RedactedSettingsNetworkMode),
				"detectedCost":      "unknown",
				"allowUpdateChecks": false,
			},
		}
		appVersion := s.cfg.AppVersion
		if appVersion == "" && s.cfg.AppVersionDev && manifest != nil && manifest.Version != "" {
			appVersion = manifest.Version
		}
		if appVersion != "" {
			payload["appVersion"] = appVersion
			if s.cfg.AppVersionDev {
				payload["appVersionDev"] = true
			}
		}
		if manifest != nil && manifest.Version != "" {
			payload["bundleVersion"] = manifest.Version
		}
		if s.cfg.DaemonVersion != "" {
			payload["daemonVersion"] = s.cfg.DaemonVersion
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
	doc, err := s.readEffectiveConfigTOMLDoc(target)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read settings file.", Code: "config_read_failed"}, false)
		return
	}
	values := extractEditableSettings(doc)
	if manifest != nil {
		if ctrl, ferr := runner.FindConfigEditorControl(manifest, "wgs_settings"); ferr == nil {
			for _, setting := range ctrl.Settings {
				k := setting.Key
				if k == "" {
					k = setting.ID
				}
				if _, ok := nextEditableSettings[k]; !ok {
					continue
				}
				if _, exists := values[k]; !exists && setting.Value != nil {
					values[k] = setting.Value
				}
			}
		}
	}
	allowedRoots := extractAllowedRoots(doc)
	workspace := s.activeWorkspaceDir()

	appSettings := s.readAppSettingsMap()
	uiVal := "classic"
	if savedUI, _ := appSettings["ui"].(string); savedUI == "next" || savedUI == "classic" {
		uiVal = savedUI
	} else if s.preferNextUI() {
		uiVal = "next"
	}

	consent, _ := appSettings["networkConsent"].(string)
	if consent != string(policy.DesktopConsentAccepted) && consent != string(policy.DesktopConsentDeferred) {
		consent = string(defaultDesktopPolicy.NetworkLinks.NetworkModes.DefaultDesktopConsent)
	}
	netMode, _ := appSettings["networkMode"].(string)
	if netMode != string(policy.NetworkPreferenceAutomatic) {
		if parsed, ok := defaultDesktopPolicy.ParseNetworkMode(netMode); ok {
			netMode = string(parsed)
		} else {
			netMode = string(policy.NetworkPreferenceAutomatic)
		}
	}
	allowUpdates := true
	if pm, ok := appSettings["privacyMode"].(bool); ok && pm {
		allowUpdates = false
	} else if cu, ok := appSettings["checkForUpdatesAtLaunch"].(bool); ok {
		allowUpdates = cu
	}

	perms := s.folderPermissionsPayload(allowedRoots, false)
	payload := map[string]any{
		"path":                   cfgPath,
		"target":                 target,
		"displayPath":            cfgPath,
		"values":                 values,
		"workspace":              workspace,
		"workspaceLabel":         workspace,
		"bundleWorkspace":        bundleRoot,
		"workingCopyLabels":      labels["workingCopyStrings"],
		"jobHistoryLabels":       labels["jobHistoryStrings"],
		"setupLabels":            labels["nextSetupStrings"],
		"parityLabels":           labels["nextSettingsStrings"],
		"allowedRoots":           perms.AllowedRoots,
		"allowedRootLabels":      perms.AllowedRootLabels,
		"allowedRootsAccessOnly": perms.AllowedRootsAccessOnly,
		"rootsRestartRequired":   perms.RootsRestartRequired,
		"workspaceRevision":      wsMoveRev,
		"setupRevision":          setupRev,
		"bundleGeneration":       bundleGen,
		"hostName":               hostName,
		"remote":                 false,
		"ui":                     uiVal,
		"network": map[string]any{
			"consent":           consent,
			"mode":              netMode,
			"detectedCost":      s.detectNetworkCost(),
			"allowUpdateChecks": allowUpdates,
		},
	}
	if freeBytes, ok := freeDiskBytes(workspace); ok {
		payload["workspaceFreeBytes"] = freeBytes
	}
	appVersion := s.cfg.AppVersion
	if appVersion == "" && s.cfg.AppVersionDev && manifest != nil && manifest.Version != "" {
		appVersion = manifest.Version
	}
	if appVersion != "" {
		payload["appVersion"] = appVersion
		if s.cfg.AppVersionDev {
			payload["appVersionDev"] = true
		}
	}
	if autoRunSetupEnabled() {
		payload["autoRunSetup"] = true
	}
	if manifest != nil && manifest.Version != "" {
		payload["bundleVersion"] = manifest.Version
	}
	if s.cfg.DaemonVersion != "" {
		payload["daemonVersion"] = s.cfg.DaemonVersion
	}
	if s.cfg.CLIVersion != "" {
		payload["cliVersion"] = s.cfg.CLIVersion
	} else if version, ok := s.lastToolsCheck()["cliVersion"].(string); ok && version != "" {
		payload["cliVersion"] = version
	}
	if bundleRoot != "" {
		if st := s.readBundleState(bundleRoot); st != nil {
			for _, key := range []string{"colorTheme", "useNamesInLinks", "healthTasksAcknowledged", "healthTasksConsentVersion", "dismissedJobIDs"} {
				if v, ok := st[key]; ok {
					payload[key] = v
				}
			}
		}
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
		baseDoc, berr := s.readBaseConfigTOMLDoc(lockedTarget)
		if berr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read base settings files.", Code: "config_read_failed"}
		}
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config.toml.", Code: "config_read_failed"}
		}
		current := extractEditableSettings(mergeConfigTOMLDocs(baseDoc, doc))
		if len(body.Expected) > 0 {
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
				for _, pair := range runner.ConfigAliases {
					if pair.Canonical == k {
						delete(doc, pair.Alias)
					}
				}
				doc[k] = normalized
			}
		}
		if len(body.Values) > 0 {
			if werr := writeConfigTOMLDocAtomically(lockedTarget, doc); werr != nil {
				return werr
			}
		}
		updatedValues = extractEditableSettings(mergeConfigTOMLDocs(baseDoc, doc))
		return nil
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}

	s.invalidateReferencesCache()
	s.refreshNativeJobAllowedRoots()

	type nextSettingsSaveResponse struct {
		Values any `json:"values"`
	}
	writeJSON(w, http.StatusOK, nextSettingsSaveResponse{
		Values: updatedValues,
	})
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
		AccessOnly             *bool    `json:"accessOnly,omitempty"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	capturedGen := s.currentWorkspaceGen()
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

	// Serialize the read/modify/publish sequence even when no restart is needed.
	s.jobRestartMu.Lock()
	defer s.jobRestartMu.Unlock()
	if body.Action == "apply" {
		doc, rerr := s.readEffectiveConfigTOMLDoc(expectedTarget)
		if rerr != nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read settings file."}, false)
			return
		}
		roots := extractAllowedRoots(doc)

		s.restartStateMu.RLock()
		needsRestart := s.rootsRestartRequired
		activeDest := s.activeDestructiveAllowed
		s.restartStateMu.RUnlock()
		outcome := "applied"
		if needsRestart {
			outcome = s.applyAllowedRootsLocked(r.Context(), capturedGen, expectedTarget)
		} else {
			s.publishNativeAllowedRootsIfGen(capturedGen, roots)
			if activeDest != nil {
				s.publishNativeDestructiveIfGen(capturedGen, *activeDest)
			}
		}
		writeJSON(w, http.StatusOK, s.folderPermissionsPayload(roots, outcome == "failed"))
		return
	}

	if body.Action == "set_access_only" {
		if body.AccessOnly == nil {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidRootChange", Code: "invalidRootChange"}, false)
			return
		}
		val := *body.AccessOnly
		var currentRoots []string
		err = auth.WithSettingsFileLock(cfgPath, func(lockedTarget string) error {
			if lockedTarget != expectedTarget {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "The active settings file has changed", Code: "stale_settings"}
			}
			baseDoc, berr := s.readBaseConfigTOMLDoc(lockedTarget)
			if berr != nil {
				return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read base settings files."}
			}
			doc, rerr := readConfigTOMLDoc(lockedTarget)
			if rerr != nil {
				return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config.toml."}
			}
			doc["server_allowed_paths_access_only"] = val
			if werr := writeConfigTOMLDocAtomically(lockedTarget, doc); werr != nil {
				return werr
			}
			currentRoots = extractAllowedRoots(mergeConfigTOMLDocs(baseDoc, doc))
			return nil
		})
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		lib := s.currentNativeLibrary()
		if lib != nil {
			lib.SetAllowedRootsAccessOnly(val)
		}
		writeJSON(w, http.StatusOK, s.folderPermissionsPayload(currentRoots, false, val))
		return
	}

	if (body.Action != "add" && body.Action != "remove") || body.Expected == nil || body.Folder == "" ||
		(body.Action == "add" && body.ConfirmedCanonicalPath == "") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidRootChange", Code: "invalidRootChange"}, false)
		return
	}

	var updatedRoots []string
	var committedAccessOnly bool
	var changed bool
	err = auth.WithSettingsFileLock(cfgPath, func(lockedTarget string) error {
		if lockedTarget != expectedTarget {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "The active settings file has changed", Code: "stale_settings"}
		}
		baseDoc, berr := s.readBaseConfigTOMLDoc(lockedTarget)
		if berr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read base settings files."}
		}
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config.toml."}
		}
		mergedDoc := mergeConfigTOMLDocs(baseDoc, doc)
		current := extractAllowedRoots(mergedDoc)
		committedAccessOnly = extractAllowedRootsAccessOnly(mergedDoc)
		if len(current) != len(body.Expected) {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "allowedRootsChanged", Code: "allowedRootsChanged"}
		}
		for i := range current {
			if current[i] != body.Expected[i] {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "allowedRootsChanged", Code: "allowedRootsChanged"}
			}
		}

		var next []string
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
				if sameCanonicalPath(existing, resolved) {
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
		if body.AccessOnly != nil {
			doc["server_allowed_paths_access_only"] = *body.AccessOnly
		}
		if werr := writeConfigTOMLDocAtomically(lockedTarget, doc); werr != nil {
			return werr
		}
		updatedRoots = next
		if body.AccessOnly != nil {
			committedAccessOnly = *body.AccessOnly
		}
		return nil
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	if body.AccessOnly != nil {
		lib := s.currentNativeLibrary()
		if lib != nil {
			lib.SetAllowedRootsAccessOnly(committedAccessOnly)
		}
	}

	s.restartStateMu.RLock()
	alreadyPending := s.rootsRestartRequired
	s.restartStateMu.RUnlock()
	outcome := "applied"
	if changed || alreadyPending {
		outcome = s.applyAllowedRootsLocked(r.Context(), capturedGen, expectedTarget)
	} else {
		s.publishNativeAllowedRootsIfGen(capturedGen, updatedRoots)
	}
	if changed {
		s.invalidateReferencesCache()
	}
	writeJSON(w, http.StatusOK, s.folderPermissionsPayload(updatedRoots, outcome == "failed"))
}

func canonicalAllowedFolder(folder string) (string, error) {
	if !isLocalAbsolutePath(folder) {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "invalidAllowedRoot", Code: "invalidAllowedRoot"}
	}
	var resolved string
	var isDir bool
	scopeErr := dataless.WithoutRecall(func() error {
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
	if scopeErr != nil || !isDir || resolved == "" || !isLocalAbsolutePath(resolved) {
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
	var body nextToolsRequest
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.CachedOnly {
		writeJSON(w, http.StatusOK, s.lastToolsCheck())
		return
	}
	wantsStream := strings.Contains(strings.ToLower(r.Header.Get("Accept")), "application/x-ndjson")
	if !wantsStream {
		raw, err := s.cachedNextTools(r.Context(), body.Diagnostics, body.Force)
		if err != nil {
			writeHTTPError(w, err, false)
			return
		}
		writeJSON(w, http.StatusOK, raw)
		return
	}
	sw := newEventStreamWriter(w, r)
	unbind := sw.BindCancel(r.Context())
	defer unbind()
	sw.Start()

	var progressMu sync.Mutex
	streamClosed := false
	defer func() {
		progressMu.Lock()
		streamClosed = true
		progressMu.Unlock()
	}()
	onProgress := func(progress toolCheckProgress) {
		progressMu.Lock()
		defer progressMu.Unlock()
		if streamClosed {
			return
		}
		event := map[string]any{
			"type":     "progress",
			"checked":  progress.Checked,
			"total":    progress.Total,
			"fraction": progress.Fraction,
		}
		if progress.Group != "" {
			event["group"] = progress.Group
		}
		_ = sw.Emit(event)
	}
	raw, err := s.cachedNextToolsWithProgress(r.Context(), body.Diagnostics, body.Force, onProgress)
	progressMu.Lock()
	streamClosed = true
	progressMu.Unlock()
	if err != nil {
		_ = sw.EmitTerminal(map[string]any{"type": "complete", "inventory": map[string]any{"status": "check_failed"}})
		return
	}
	_ = sw.EmitTerminal(map[string]any{"type": "complete", "inventory": raw})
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

	coreCanons := make([]string, 0, 3)
	for _, c := range []string{appCanon, runtimeCanon, workspaceCanon} {
		if c != "" {
			coreCanons = append(coreCanons, c)
		}
	}

	type externalCandidate struct {
		canon     string
		bytes     int64
		hardlinks map[string]int64
	}
	folders := make(map[string]storageUsageEntry, len(items))
	var externalCandidates []externalCandidate
	for _, item := range items {
		nested := make([]string, 0)
		for _, other := range items {
			if other.canon != "" && !samePath(item.canon, other.canon) && classic.PathContains(item.canon, other.canon) {
				nested = append(nested, other.canon)
			}
		}
		hardlinks := make(map[string]int64)
		b := classic.RecursiveDirectoryBytes(item.canon, &classic.DiskUsageOptions{ExcludePaths: nested, HardlinkSizes: hardlinks})
		folders[item.key] = storageUsageEntry{Path: item.resolved, Bytes: b}
		insideCore := false
		for _, core := range coreCanons {
			if classic.PathContains(core, item.canon) {
				insideCore = true
				break
			}
		}
		if !insideCore && item.canon != "" {
			externalCandidates = append(externalCandidates, externalCandidate{canon: item.canon, bytes: b, hardlinks: hardlinks})
		}
	}

	// Deduplicate canonical external folders
	// so two settings pointing to the same directory (or nested directories) are never double-counted.
	uniqueExternal := make([]externalCandidate, 0, len(externalCandidates))
	for i, cand := range externalCandidates {
		dup := false
		for j := 0; j < i; j++ {
			if samePath(externalCandidates[j].canon, cand.canon) {
				dup = true
				break
			}
		}
		if !dup {
			uniqueExternal = append(uniqueExternal, cand)
		}
	}

	topExternal := make([]externalCandidate, 0, len(uniqueExternal))
	for i, cand := range uniqueExternal {
		containedInOther := false
		for j, other := range uniqueExternal {
			if i != j && classic.PathContains(other.canon, cand.canon) {
				containedInOther = true
				break
			}
		}
		if !containedInOther {
			topExternal = append(topExternal, cand)
		}
	}

	var externalBytes int64
	for _, folder := range topExternal {
		containsCore := false
		for _, core := range coreCanons {
			if classic.PathContains(folder.canon, core) {
				containsCore = true
				break
			}
		}
		if containsCore {
			// The display includes core files, so only this overlapping layout
			// needs another walk to exclude them from the external contribution.
			externalBytes += classic.RecursiveDirectoryBytes(folder.canon, &classic.DiskUsageOptions{ExcludePaths: coreCanons, SeenInodes: seen})
			continue
		}
		for _, cand := range uniqueExternal {
			if !classic.PathContains(folder.canon, cand.canon) {
				continue
			}
			contribution := cand.bytes
			for id, size := range cand.hardlinks {
				if _, duplicate := seen[id]; duplicate {
					contribution -= size
				} else {
					seen[id] = struct{}{}
				}
			}
			externalBytes += contribution
		}
	}

	appContribution := appDataBytes
	if samePath(appCanon, runtimeCanon) || samePath(appCanon, workspaceCanon) {
		appContribution = 0
	}
	runtimeContribution := runtimeBytes
	if samePath(runtimeCanon, workspaceCanon) {
		runtimeContribution = 0
	}

	return storageSummaryResponse{
		AppData:   storageUsageEntry{Path: appSupport, Bytes: appDataBytes},
		Runtime:   storageUsageEntry{Path: runtimeRoot, Bytes: runtimeBytes},
		Workspace: storageUsageEntry{Path: workspace, Bytes: workspaceBytes},
		Folders:   folders,
		Total:     appContribution + runtimeContribution + workspaceBytes + externalBytes,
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
	doc, err := s.readCachedConfigTOMLDoc(target)
	if err != nil {
		return out
	}
	for _, k := range movableFolderKeys {
		if raw, ok := doc[k].(string); ok && strings.TrimSpace(raw) != "" {
			p := expandHomePath(strings.TrimSpace(raw))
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

	classifier := s.cfg.StorageClassifier
	if classifier == nil {
		classifier = ClassifyStoragePaths
	}

	paths := make([]string, len(entries))
	for i, e := range entries {
		paths[i] = e.path
	}
	results, err := classifier(r.Context(), paths)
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
	return parseConfigTOMLDoc(raw)
}

func parseConfigTOMLDoc(raw []byte) (map[string]any, error) {
	doc := make(map[string]any)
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
	mode := configCredentialMode
	if info, serr := os.Stat(target); serr == nil && info.Mode().Perm() != 0 {
		mode = info.Mode().Perm()
	}
	if remoteTbl, ok := doc["remote_access"].(map[string]any); ok {
		if enabled, _ := remoteTbl["enabled"].(bool); enabled && runtime.GOOS != "windows" {
			mode = configCredentialMode
		}
	}
	return configSaveError(writeFileAtomic(target, encoded, mode))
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
		} else {
			for _, pair := range runner.ConfigAliases {
				if pair.Canonical == k {
					if av, aok := doc[pair.Alias]; aok {
						values[k] = av
						break
					}
				}
			}
		}
	}
	return values
}

func extractAllowedRootsAccessOnly(doc map[string]any) bool {
	raw, ok := doc["server_allowed_paths_access_only"]
	if !ok || raw == nil {
		return false
	}
	b, ok := raw.(bool)
	return ok && b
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

// cliRootForPython locates the single CLI installation root owning pyPath
// (matching source_checkout_root() in src/wgsextract_cli/core/install_record.py).
func cliRootForPython(pyPath string) string {
	pyPath = strings.TrimSpace(pyPath)
	if pyPath == "" {
		return ""
	}
	if resolved := resolveExecutableFile(pyPath); resolved != "" {
		pyPath = resolved
	}
	if appDir := pixiAppDirForPython(pyPath); appDir != "" {
		return appDir
	}
	cur := filepath.Clean(pyPath)
	if info, err := os.Stat(cur); err == nil && !info.IsDir() {
		cur = filepath.Dir(cur)
	}
	// Walk ancestors looking for Pixi layout (<root>/.pixi/envs/<env>/...) or
	// install.toml / pyproject.toml for this CLI installation.
	for depth := 0; depth < 8 && cur != ""; depth++ {
		if strings.EqualFold(filepath.Base(cur), ".pixi") {
			return filepath.Dir(cur)
		}
		if info, err := os.Stat(filepath.Join(cur, "install.toml")); err == nil && !info.IsDir() {
			return cur
		}
		if raw, err := os.ReadFile(filepath.Join(cur, "pyproject.toml")); err == nil {
			var doc map[string]any
			if toml.Unmarshal(raw, &doc) == nil {
				if proj, ok := doc["project"].(map[string]any); ok && proj["name"] == "wgsextract-cli" {
					return cur
				}
			}
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return filepath.Dir(filepath.Clean(pyPath))
}

func sameInterpreterFile(a, b string) bool {
	if filepath.Clean(a) == filepath.Clean(b) || sameCanonicalPath(a, b) {
		return true
	}
	if ea, errA := filepath.EvalSymlinks(a); errA == nil {
		if eb, errB := filepath.EvalSymlinks(b); errB == nil && filepath.Clean(ea) == filepath.Clean(eb) {
			return true
		}
	}
	return confined.SamePathObject(a, b)
}

// cliRootForActivePython resolves the owning CLI root for pyPath, matching it
// against the installed runtime (including detached Pixi environments and
// symlinked interpreter aliases like python3 -> python) before falling back
// to cliRootForPython for unrelated interpreters.
func (s *Server) cliRootForActivePython(pyPath string) string {
	pyPath = strings.TrimSpace(pyPath)
	if pyPath == "" {
		return ""
	}
	resolvedPy := pyPath
	if r := resolveExecutableFile(pyPath); r != "" {
		resolvedPy = r
	}
	supportDir := strings.TrimSpace(s.cfg.AppSupportDir)
	if supportDir == "" {
		supportDir = runner.AppSupportDirectory()
	}
	if rtExec, rtAppDir, _, _ := jobs.ResolveInstalledRuntimeRoot(supportDir); rtAppDir != "" {
		resolvedRT := rtExec
		if r := resolveExecutableFile(rtExec); r != "" {
			resolvedRT = r
		}
		if sameInterpreterFile(resolvedRT, resolvedPy) {
			return rtAppDir
		}
	}
	return cliRootForPython(resolvedPy)
}

// activeCLIInstallRoot resolves the SINGLE active CLI installation root once,
// matching daemon/cmd/wgsextractd/main.go and core/install_record.py so a per-user
// CLI never falls through to an unrelated machine-wide installation.
func (s *Server) activeCLIInstallRoot() string {
	if pyPath := strings.TrimSpace(s.cfg.PythonExecutable); pyPath != "" {
		return s.cliRootForActivePython(pyPath)
	}
	if pyPF, ok := s.cfg.PreflightEvaluator.(*jobs.PythonPreflightEvaluator); ok && pyPF != nil {
		if pyPath := strings.TrimSpace(pyPF.Executable); pyPath != "" {
			return s.cliRootForActivePython(pyPath)
		}
		if pyPF.ResolvePython != nil {
			if pyPath, _, _ := pyPF.ResolvePython(); strings.TrimSpace(pyPath) != "" {
				return s.cliRootForActivePython(pyPath)
			}
		}
	}
	if cliRoot := strings.TrimSpace(os.Getenv("WGSEXTRACT_CLI_ROOT")); cliRoot != "" {
		return filepath.Clean(cliRoot)
	}
	if appDir := strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")); appDir != "" {
		return filepath.Clean(appDir)
	}
	// Exact same default-runtime fallback as daemon/cmd/wgsextractd/main.go:441-453,
	// preserving the owning app directory even for detached Pixi environments.
	supportDir := strings.TrimSpace(s.cfg.AppSupportDir)
	if supportDir == "" {
		supportDir = runner.AppSupportDirectory()
	}
	if supportDir != "" {
		if _, appDir, _, _ := jobs.ResolveInstalledRuntimeRoot(supportDir); appDir != "" {
			return appDir
		}
		defaultAppDir := filepath.Join(supportDir, "runtime", "wgsextract-cli", "app")
		if info, err := os.Stat(defaultAppDir); err == nil && info.IsDir() {
			return defaultAppDir
		}
	}
	if s.cfg.RepoResourcesDir != "" {
		return filepath.Clean(filepath.Dir(filepath.Dir(s.cfg.RepoResourcesDir)))
	}
	return ""
}

func (s *Server) machineConfigFilePath() string {
	if s.cfg.MachineConfigFilePath != "" {
		return s.cfg.MachineConfigFilePath
	}
	cliRoot := s.activeCLIInstallRoot()
	if cliRoot == "" {
		return ""
	}
	recordPath := filepath.Join(cliRoot, "install.toml")
	raw, err := os.ReadFile(recordPath)
	if err != nil {
		return ""
	}
	var rec map[string]any
	if err := toml.Unmarshal(raw, &rec); err != nil {
		return ""
	}
	if scope, _ := rec["scope"].(string); scope != "machine" {
		return ""
	}
	if dataRoot, ok := rec["data_root"].(string); ok && filepath.IsAbs(dataRoot) {
		return filepath.Join(dataRoot, "config.toml")
	}
	if runtime.GOOS == "windows" {
		progData := strings.TrimSpace(os.Getenv("ProgramData"))
		if progData == "" || !filepath.IsAbs(progData) {
			progData = strings.TrimSpace(os.Getenv("ALLUSERSPROFILE"))
		}
		if progData == "" || !filepath.IsAbs(progData) {
			sysDrive := strings.TrimSpace(os.Getenv("SystemDrive"))
			if sysDrive == "" {
				sysDrive = "C:"
			}
			progData = filepath.Join(sysDrive+string(os.PathSeparator), "ProgramData")
		}
		return filepath.Join(progData, "WGSExtract", "config.toml")
	}
	return ""
}

// normalizeConfigAliases maps legacy config.toml aliases onto canonical keys on
// a single TOML layer in deterministic Python CONFIG_ALIASES order (matching core/config.py:378-380).
func normalizeConfigAliases(doc map[string]any) map[string]any {
	if len(doc) == 0 {
		return map[string]any{}
	}
	out := make(map[string]any, len(doc))
	for k, v := range doc {
		out[k] = v
	}
	for _, pair := range runner.ConfigAliases {
		if val, hasAlias := out[pair.Alias]; hasAlias {
			if _, hasCanonical := out[pair.Canonical]; !hasCanonical {
				out[pair.Canonical] = val
			}
			delete(out, pair.Alias)
		}
	}
	return out
}

// ActiveLegacyConfigPath returns the single active legacy per-user config.toml
// path (matching Python core/config.py's active_legacy_config_path), or "" if none exists.
func ActiveLegacyConfigPath() string {
	candidates := legacyConfigCandidates()
	for _, candidate := range candidates {
		if candidate == "" {
			continue
		}
		info, err := os.Stat(candidate)
		if err == nil && !info.IsDir() {
			return candidate
		}
	}
	return ""
}

func legacyConfigCandidates() []string {
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "darwin":
		if home == "" {
			return nil
		}
		return []string{
			filepath.Join(home, ".config", "wgsextract", "config.toml"),
			filepath.Join(home, "Library", "Application Support", "wgsextract", "config.toml"),
		}
	case "windows":
		base := strings.TrimSpace(os.Getenv("WIN_PD_OVERRIDE_LOCAL_APPDATA"))
		if base == "" {
			base = strings.TrimSpace(os.Getenv("LOCALAPPDATA"))
		}
		if base == "" {
			return nil
		}
		return []string{filepath.Join(base, "theontho", "wgsextract", "config.toml")}
	default:
		base := strings.TrimSpace(os.Getenv("XDG_CONFIG_HOME"))
		if base == "" || !filepath.IsAbs(base) {
			if home == "" {
				return nil
			}
			base = filepath.Join(home, ".config")
		}
		return []string{filepath.Join(base, "wgsextract", "config.toml")}
	}
}

func mergeNestedTOMLMaps(base, overlay map[string]any) map[string]any {
	merged := make(map[string]any, len(base)+len(overlay))
	for k, v := range base {
		merged[k] = v
	}
	for k, v := range overlay {
		if baseTbl, okBase := base[k].(map[string]any); okBase {
			if ovTbl, okOv := v.(map[string]any); okOv {
				merged[k] = mergeNestedTOMLMaps(baseTbl, ovTbl)
				continue
			}
		}
		merged[k] = v
	}
	return merged
}

func mergeConfigTOMLDocs(defaults, overlay map[string]any) map[string]any {
	normDefaults := normalizeConfigAliases(defaults)
	normOverlay := normalizeConfigAliases(overlay)
	if len(normDefaults) == 0 {
		return normOverlay
	}
	return mergeNestedTOMLMaps(normDefaults, normOverlay)
}

func (s *Server) shouldLayerLegacyConfig(userTarget string) bool {
	if s.cfg.ExplicitConfigFile {
		return false
	}
	if s.cfg.ConfigFilePath == "" {
		return true
	}
	s.bundleMu.RLock()
	wsDir := s.workspaceDir
	s.bundleMu.RUnlock()
	if wsDir == "" {
		return false
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if resolvedWS, err := auth.RealPathAllowingMissing(wsCfg); err == nil {
		wsCfg = resolvedWS
	}
	return filepath.Clean(userTarget) == filepath.Clean(wsCfg)
}

func (s *Server) readBaseConfigTOMLDoc(userTarget string) (map[string]any, error) {
	if s.cfg.ExplicitConfigFile {
		return map[string]any{}, nil
	}
	canonicalTarget := filepath.Clean(userTarget)
	if userTarget != "" {
		if r, err := auth.RealPathAllowingMissing(userTarget); err == nil {
			canonicalTarget = filepath.Clean(r)
		}
	}
	layers := s.effectiveConfigLayerPathsFor(userTarget)
	merged := map[string]any{}
	for _, layerPath := range layers {
		resolved := layerPath
		if r, err := auth.RealPathAllowingMissing(layerPath); err == nil {
			resolved = r
		}
		if userTarget != "" && filepath.Clean(resolved) == canonicalTarget {
			continue
		}
		layerDoc, err := readConfigTOMLDoc(resolved)
		if err != nil {
			return nil, fmt.Errorf("config layer %s: %w", layerPath, err)
		}
		merged = mergeConfigTOMLDocs(merged, layerDoc)
	}
	return merged, nil
}

func (s *Server) readCachedConfigTOMLDoc(resolved string) (map[string]any, error) {
	if resolved == "" {
		return map[string]any{}, nil
	}
	clean := filepath.Clean(resolved)
	parent := filepath.Dir(clean)
	base := filepath.Base(clean)
	meta, serr := confined.StatInDirNoFollow(parent, base)
	if serr != nil {
		if errors.Is(serr, os.ErrNotExist) {
			return map[string]any{}, nil
		}
		if s.onSettingsDiskRead != nil {
			s.onSettingsDiskRead("config_toml", clean)
		}
		return readConfigTOMLDoc(clean)
	}
	if !meta.IsRegular || meta.IsSymlink || meta.IsOnlineOnly {
		if s.onSettingsDiskRead != nil {
			s.onSettingsDiskRead("config_toml", clean)
		}
		return readConfigTOMLDoc(clean)
	}
	stamp := stampFromMeta(meta)
	f, openedMeta, err := confined.OpenRegularInDirNoFollow(parent, base, false)
	if errors.Is(err, os.ErrNotExist) {
		return map[string]any{}, nil
	}
	if err != nil {
		if s.onSettingsDiskRead != nil {
			s.onSettingsDiskRead("config_toml", clean)
		}
		return readConfigTOMLDoc(clean)
	}
	defer f.Close()
	if s.onSettingsDiskRead != nil {
		s.onSettingsDiskRead("config_toml", clean)
	}
	// ReFS can retain the entire metadata stamp across an in-place edit.
	// Validate bytes on every read, but reuse the parsed document when unchanged.
	raw, err := io.ReadAll(f)
	if err != nil {
		return nil, err
	}
	digest := sha256.Sum256(raw)
	if stampFromMeta(openedMeta) == stamp {
		if doc, ok := s.settingsCache.getConfigDoc(clean, stamp, digest); ok {
			return doc, nil
		}
	}
	doc, err := parseConfigTOMLDoc(raw)
	if err != nil {
		return nil, err
	}
	if after, aerr := confined.FileHandleMeta(f); aerr == nil &&
		stampFromMeta(openedMeta) == stamp && stampFromMeta(after) == stamp {
		s.settingsCache.putConfigDoc(clean, stamp, digest, doc)
	}
	return doc, nil
}

func (s *Server) readEffectiveConfigTOMLDoc(userTarget string) (map[string]any, error) {
	layers := s.effectiveConfigLayerPathsFor(userTarget)
	merged := map[string]any{}
	for _, layerPath := range layers {
		resolved := layerPath
		if r, err := auth.RealPathAllowingMissing(layerPath); err == nil {
			resolved = r
		}
		layerDoc, err := s.readCachedConfigTOMLDoc(resolved)
		if err != nil {
			return nil, fmt.Errorf("config %s: %w", layerPath, err)
		}
		merged = mergeConfigTOMLDocs(merged, layerDoc)
	}
	return merged, nil
}

// StartupConfigOptions configures daemon startup config layer loading.
type StartupConfigOptions struct {
	ExplicitConfigFile    string
	WorkspaceDir          string
	MachineConfigFilePath string
	PythonExecutable      string
	AppSupportDir         string
	RepoResourcesDir      string
}

// LoadEffectiveStartupConfig reads, validates, normalizes aliases on, and merges
// all active config layers for daemon startup (explicit single file when
// ExplicitConfigFile != "", else machine -> active legacy -> workspace).
// Returns the merged effective document, the primary config path, and any parse error.
func LoadEffectiveStartupConfig(opts StartupConfigOptions) (map[string]any, string, error) {
	explicit := strings.TrimSpace(opts.ExplicitConfigFile)
	if explicit != "" {
		resolved := explicit
		if r, err := auth.RealPathAllowingMissing(explicit); err == nil {
			resolved = r
		}
		raw, err := readConfigTOMLDoc(resolved)
		if err != nil {
			return nil, explicit, fmt.Errorf("config %s: %w", explicit, err)
		}
		return normalizeConfigAliases(raw), explicit, nil
	}

	probe := &Server{
		cfg: Config{
			MachineConfigFilePath: opts.MachineConfigFilePath,
			PythonExecutable:      opts.PythonExecutable,
			AppSupportDir:         opts.AppSupportDir,
			RepoResourcesDir:      opts.RepoResourcesDir,
		},
		workspaceDir: strings.TrimSpace(opts.WorkspaceDir),
	}
	primary := probe.activeConfigFilePath()
	target := primary
	if primary != "" {
		if r, err := auth.RealPathAllowingMissing(primary); err == nil {
			target = r
		}
	}
	doc, err := probe.readEffectiveConfigTOMLDoc(target)
	if err != nil {
		return nil, primary, err
	}
	return doc, primary, nil
}

// ExtractAllowedRootsFromDoc extracts validated server_allowed_paths from a merged config doc.
func ExtractAllowedRootsFromDoc(doc map[string]any) []string {
	return extractAllowedRoots(doc)
}

// activeUseType resolves effective use_type (user config.toml over machine defaults),
// defaulting to personal ONLY when genuinely absent, and failing closed on read,
// TOML parse, type, or value errors.
func (s *Server) activeUseType() (policy.UseType, *auth.HTTPError) {
	userTarget := ""
	if cfgPath := s.activeConfigFilePath(); cfgPath != "" {
		resolved, err := auth.RealPathAllowingMissing(cfgPath)
		if err != nil {
			return "", &auth.HTTPError{
				Status:  http.StatusInternalServerError,
				Message: "Could not resolve settings file for use_type.",
				Code:    "config_read_failed",
			}
		}
		userTarget = resolved
	}
	doc, err := s.readEffectiveConfigTOMLDoc(userTarget)
	if err != nil {
		return "", &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Could not read settings file for use_type.",
			Code:    "config_read_failed",
		}
	}
	rawVal, exists := doc["use_type"]
	if !exists || rawVal == nil {
		return defaultDesktopPolicy.DefaultUseType(), nil
	}
	rawStr, ok := rawVal.(string)
	if !ok {
		return "", &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: "Invalid non-string use_type in config.toml.",
			Code:    "config_read_failed",
		}
	}
	parsed, valid := defaultDesktopPolicy.ParseUseType(rawStr)
	if !valid {
		return "", &auth.HTTPError{
			Status:  http.StatusInternalServerError,
			Message: fmt.Sprintf("Invalid use_type %q in config.toml.", rawStr),
			Code:    "config_read_failed",
		}
	}
	return parsed, nil
}

func validSettingValue(key string, value any) bool {
	switch key {
	case "keep_awake", "atomic_outputs":
		_, ok := value.(bool)
		return ok
	case "use_type":
		s, ok := value.(string)
		if !ok {
			return false
		}
		_, valid := defaultDesktopPolicy.ParseUseType(s)
		return valid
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
		return ok && f >= 0 && f < 1<<63
	default:
		s, ok := value.(string)
		return ok && !strings.ContainsRune(s, 0)
	}
}

func normalizeSettingValueForTOML(key string, value any) any {
	switch key {
	case "use_type":
		if s, ok := value.(string); ok {
			if parsed, valid := defaultDesktopPolicy.ParseUseType(s); valid {
				return string(parsed)
			}
		}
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

// readAppSettingsFile distinguishes missing (ENOENT) from IO read errors and malformed/non-object
// JSON (such as `null` or `[]`).
func readAppSettingsFile(target string) (doc map[string]any, unreadable bool, ioErr error) {
	raw, err := os.ReadFile(target)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return make(map[string]any), false, nil
		}
		return nil, true, err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	var parsed any
	if err := dec.Decode(&parsed); err != nil {
		return make(map[string]any), true, nil
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return make(map[string]any), true, nil
	}
	obj, ok := parsed.(map[string]any)
	if !ok || obj == nil {
		return make(map[string]any), true, nil
	}
	return obj, false, nil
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
	doc, _, err := readAppSettingsFile(s.cfg.AppSettingsFilePath)
	if err != nil || doc == nil {
		return map[string]any{}
	}
	return doc
}

func (s *Server) updateAppSettingsMap(mutate func(m map[string]any)) error {
	return s.updateAppSettingsMapWithRecovery(mutate, true)
}

// Automatic history saves must not recover a malformed shared settings file.
func (s *Server) updateAppSettingsMapWithRecovery(mutate func(m map[string]any), recoverUnreadable bool) error {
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
		doc, unreadable, ioErr := readAppSettingsFile(target)
		if ioErr != nil {
			// Refuse to overwrite an existing settings file that failed with an IO/permission error;
			// it may hold the only record of a moved users workspace.
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read app settings file.", Code: "settings_read_failed"}
		}
		if doc == nil {
			doc = make(map[string]any)
		}
		if unreadable {
			if !recoverUnreadable {
				return errors.New("could not save last programs check: unreadable app settings")
			}
			// Preserve malformed/non-object settings beside the new file (matching workspace-location.ts).
			kept := fmt.Sprintf("%s.unreadable-%d", target, time.Now().UnixMilli())
			if err := os.Rename(target, kept); err != nil {
				return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not preserve unreadable app settings file.", Code: "settings_preserve_failed"}
			}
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
	if err := atomicfile.Replace(tmp, target); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}
