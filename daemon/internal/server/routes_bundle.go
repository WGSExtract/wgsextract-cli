package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	maxRememberedBundlePicks = 16
	bundleStateFileName      = "state.json"
)

var (
	localeFilePattern = regexp.MustCompile(`^strings\.([A-Za-z0-9_-]+)\.toml$`)
	bundleArchiveExts = []string{".tar.gz", ".tgz", ".tar", ".zip"}
)

type localeOption struct {
	Code           string `json:"code"`
	DisplayName    string `json:"displayName"`
	IsAITranslated bool   `json:"isAITranslated"`
}

func (s *Server) activeBundleRoot() string {
	s.bundleMu.RLock()
	root := s.bundleRoot
	s.bundleMu.RUnlock()
	if root != "" {
		return root
	}
	return s.cfg.BundleRoot
}

func (s *Server) currentManifest() (*runner.BundleManifest, error) {
	s.bundleMu.RLock()
	m := s.manifest
	root := s.bundleRoot
	s.bundleMu.RUnlock()
	if m != nil {
		return m, nil
	}
	if root == "" {
		root = s.cfg.BundleRoot
	}
	if root == "" {
		return nil, errors.New("no bundle is configured")
	}
	loaded, err := runner.LoadManifestFromRoot(root)
	if err != nil {
		return nil, err
	}
	s.bundleMu.Lock()
	if s.bundleRoot == "" || s.bundleRoot == root {
		s.bundleRoot = root
		s.manifest = loaded
	} else {
		loaded = s.manifest
	}
	s.bundleMu.Unlock()
	return loaded, nil
}

func (s *Server) snapshotBundleForRequest() (bundleRoot string, manifest *runner.BundleManifest, gen int64, herr *auth.HTTPError) {
	manifest, err := s.currentManifest()
	if err != nil {
		return "", nil, 0, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle manifest is not available.", Code: "bundle_unavailable"}
	}
	s.bundleMu.RLock()
	defer s.bundleMu.RUnlock()
	if s.setupContextChanging {
		return "", nil, 0, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}
	}
	return s.bundleRoot, manifest, s.bundleGeneration, nil
}

// RememberPickedBundle authorizes path for a subsequent POST /api/bundle/load (bounded FIFO of 16),
// matching gui/app/web/src/server/routes/bundle.ts.
func (s *Server) RememberPickedBundle(pickedPath string) {
	if pickedPath == "" {
		return
	}
	s.pickedBundlesMu.Lock()
	defer s.pickedBundlesMu.Unlock()
	if s.pickedBundles == nil {
		s.pickedBundles = make(map[string]struct{})
	}
	if _, exists := s.pickedBundles[pickedPath]; !exists {
		s.pickedOrder = append(s.pickedOrder, pickedPath)
		s.pickedBundles[pickedPath] = struct{}{}
		for len(s.pickedOrder) > maxRememberedBundlePicks {
			evict := s.pickedOrder[0]
			s.pickedOrder = s.pickedOrder[1:]
			delete(s.pickedBundles, evict)
		}
	}
}

func (s *Server) consumePickedBundle(requested string) bool {
	s.pickedBundlesMu.Lock()
	defer s.pickedBundlesMu.Unlock()
	if _, ok := s.pickedBundles[requested]; !ok {
		return false
	}
	delete(s.pickedBundles, requested)
	for i, p := range s.pickedOrder {
		if p == requested {
			s.pickedOrder = append(s.pickedOrder[:i], s.pickedOrder[i+1:]...)
			break
		}
	}
	return true
}

func isBundleFileOrDir(p string) bool {
	lower := strings.ToLower(filepath.Base(p))
	if lower == "manifest.json" {
		return true
	}
	for _, ext := range bundleArchiveExts {
		if strings.HasSuffix(lower, ext) {
			return true
		}
	}
	info, err := os.Stat(p)
	return err == nil && info.IsDir()
}

// handleLocales serves GET /api/locales. This route is explicitly remote-allowed (matching
// auth.IsRemoteSessionAllowedRoute) while respecting remote-access rollback suppression.
func (s *Server) handleLocales(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	defaultCode := "en"
	bundleRoot := s.activeBundleRoot()
	if manifest, err := s.currentManifest(); err == nil && manifest != nil && manifest.DefaultLocalizationCode != "" {
		defaultCode = manifest.DefaultLocalizationCode
	}

	seen := make(map[string]localeOption)
	if s.cfg.RepoResourcesDir != "" {
		for _, opt := range readLocalesFromDir(filepath.Join(s.cfg.RepoResourcesDir, "BuiltinStrings"), false) {
			seen[opt.Code] = opt
		}
	}
	if bundleRoot != "" {
		for _, opt := range readLocalesFromDir(filepath.Join(bundleRoot, "strings"), true) {
			if prev, exists := seen[opt.Code]; exists {
				if opt.DisplayName == opt.Code && prev.DisplayName != "" {
					opt.DisplayName = prev.DisplayName
				}
			}
			seen[opt.Code] = opt
		}
	}
	if _, hasDef := seen[defaultCode]; !hasDef {
		seen[defaultCode] = localeOption{Code: defaultCode, DisplayName: defaultCode, IsAITranslated: false}
	}

	options := make([]localeOption, 0, len(seen))
	for _, opt := range seen {
		options = append(options, opt)
	}
	sort.Slice(options, func(i, j int) bool {
		if options[i].Code == defaultCode {
			return true
		}
		if options[j].Code == defaultCode {
			return false
		}
		return strings.ToLower(options[i].DisplayName) < strings.ToLower(options[j].DisplayName)
	})

	if info.remoteSession != nil && s.isRemoteAccessSuppressed() {
		writeHTTPError(w, auth.RemoteAccessSuppressedError(), false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"defaultLocalizationCode": defaultCode,
		"options":                 options,
	})
}

func readLocalesFromDir(dir string, readAIFlag bool) []localeOption {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil
	}
	var out []localeOption
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		m := localeFilePattern.FindStringSubmatch(entry.Name())
		if len(m) != 2 {
			continue
		}
		code := m[1]
		opt := localeOption{Code: code, DisplayName: code}
		if raw, err := os.ReadFile(filepath.Join(dir, entry.Name())); err == nil {
			var doc map[string]any
			if toml.Unmarshal(raw, &doc) == nil {
				if lang, ok := doc["language"].(map[string]any); ok {
					if name, ok := lang["name"].(string); ok && strings.TrimSpace(name) != "" {
						opt.DisplayName = strings.TrimSpace(name)
					}
					if readAIFlag {
						if b, ok := lang["aiTranslated"].(bool); ok {
							opt.IsAITranslated = b
						} else if s, ok := lang["aiTranslated"].(string); ok {
							lower := strings.ToLower(strings.TrimSpace(s))
							opt.IsAITranslated = lower == "true" || lower == "yes" || lower == "1"
						}
					}
				}
			}
		}
		out = append(out, opt)
	}
	return out
}

func (s *Server) handleManifest(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	bundleRoot, manifest, gen, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	s.bundleMu.RLock()
	setupRev := s.setupRevision
	moveRev := s.workspaceMoveRevision
	s.bundleMu.RUnlock()

	locale := r.URL.Query().Get("locale")
	if locale == "" {
		locale = s.cfg.DefaultLocale
	}
	if locale == "" {
		locale = manifest.DefaultLocalizationCode
	}
	if locale == "" {
		locale = "en"
	}

	state := s.readBundleState(bundleRoot)
	netSettings := s.readNetworkSettingsPayload()
	wsDir := s.activeWorkspaceDir()

	payload := map[string]any{
		"bundleRoot":              bundleRoot,
		"localizationCode":        locale,
		"defaultLocalizationCode": manifest.DefaultLocalizationCode,
		"manifest":                manifest.Raw,
		"bundleState":             state,
		"networkSettings":         netSettings,
		"workspaceLocation": map[string]any{
			"path":      wsDir,
			"isDefault": true,
		},
		"workspaceMoveRevision": moveRev,
		"setupRevision":         setupRev,
		"bundleGeneration":      gen,
	}
	if s.cfg.AppVersion != "" {
		payload["appVersion"] = s.cfg.AppVersion
	}
	if s.nextRoot != nil {
		appSettings := s.readAppSettingsMap()
		uiVal := "classic"
		if savedUI, _ := appSettings["ui"].(string); savedUI == "next" || savedUI == "classic" {
			uiVal = savedUI
		} else if s.preferNextUI() {
			uiVal = "next"
		}
		payload["uiPreference"] = uiVal
	}
	writeJSON(w, http.StatusOK, payload)
}

func (s *Server) handleNetworkSettingsGet(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	writeJSON(w, http.StatusOK, s.readNetworkSettingsPayload())
}

func (s *Server) handleNetworkSettingsSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Mode                    *string `json:"mode"`
		Consent                 *string `json:"consent"`
		PrivacyMode             *bool   `json:"privacyMode"`
		CheckForUpdatesAtLaunch *bool   `json:"checkForUpdatesAtLaunch"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.Mode != nil {
		switch *body.Mode {
		case "off", "low", "full", "automatic":
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid network mode.", Code: "usage"}, false)
			return
		}
	}
	if body.Consent != nil {
		switch *body.Consent {
		case "pending", "accepted", "deferred":
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid network consent.", Code: "usage"}, false)
			return
		}
	}
	if err := s.updateAppSettingsMap(func(m map[string]any) {
		if body.Mode != nil {
			m["networkMode"] = *body.Mode
		}
		if body.Consent != nil {
			m["networkConsent"] = *body.Consent
		}
		if body.PrivacyMode != nil {
			m["privacyMode"] = *body.PrivacyMode
		}
		if body.CheckForUpdatesAtLaunch != nil {
			m["checkForUpdatesAtLaunch"] = *body.CheckForUpdatesAtLaunch
		}
	}); err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, s.readNetworkSettingsPayload())
}

func (s *Server) readNetworkSettingsPayload() map[string]any {
	m := s.readAppSettingsMap()
	mode, _ := m["networkMode"].(string)
	if mode != "off" && mode != "low" && mode != "full" && mode != "automatic" {
		mode = "automatic"
	}
	consent, _ := m["networkConsent"].(string)
	if consent != "accepted" && consent != "deferred" {
		consent = "pending"
	}
	privacyMode, _ := m["privacyMode"].(bool)
	allowUpdates := !privacyMode
	if !privacyMode {
		if cu, ok := m["checkForUpdatesAtLaunch"].(bool); ok {
			allowUpdates = cu
		}
	}
	effective := mode
	if effective == "automatic" {
		if s.cfg.EffectiveNetworkMode != nil {
			effective = s.cfg.EffectiveNetworkMode()
		} else {
			effective = "full"
		}
	}
	if consent != "accepted" {
		effective = "off"
	}
	return map[string]any{
		"mode":                    mode,
		"consent":                 consent,
		"effectiveMode":           effective,
		"privacyMode":             privacyMode,
		"checkForUpdatesAtLaunch": allowUpdates,
	}
}

func (s *Server) handleBundleLoad(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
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
	requested := strings.TrimSpace(body.Path)
	if requested == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected a non-empty bundle path.", Code: "usage"}, false)
		return
	}
	if !s.consumePickedBundle(requested) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Bundles can only be loaded from a path chosen in the file dialog.", Code: "forbidden"}, false)
		return
	}

	var (
		newRoot  string
		manifest *runner.BundleManifest
		err      error
	)
	if s.cfg.BundleLoaderFunc != nil {
		newRoot, manifest, err = s.cfg.BundleLoaderFunc(r.Context(), requested)
	} else {
		newRoot, manifest, err = loadBundleFromPath(requested)
	}
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: err.Error(), Code: "bundle_load_failed"}, false)
		return
	}

	// Switch bundle atomically, terminating tracked bundle processes & stopping any active managed job server.
	s.bundleMu.Lock()
	s.setupContextChanging = true
	s.bundleMu.Unlock()

	defer func() {
		s.bundleMu.Lock()
		s.setupContextChanging = false
		s.bundleMu.Unlock()
	}()

	stopCtx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	if s.jobMgr != nil {
		_ = s.jobMgr.Stop(stopCtx, nil)
	}
	if s.pm != nil {
		_ = s.pm.TerminateAll(stopCtx)
	}

	s.bundleMu.Lock()
	s.bundleRoot = newRoot
	s.manifest = manifest
	s.dynamicActions = make(map[string][]runner.ActionSpec)
	s.setupRevision++
	s.bundleGeneration++
	gen := s.bundleGeneration
	setupRev := s.setupRevision
	s.bundleMu.Unlock()

	writeJSON(w, http.StatusOK, map[string]any{
		"bundleRoot":       newRoot,
		"manifest":         manifest.Raw,
		"bundleGeneration": gen,
		"setupRevision":    setupRev,
	})
}

func loadBundleFromPath(requested string) (string, *runner.BundleManifest, error) {
	resolved, err := filepath.Abs(requested)
	if err != nil {
		return "", nil, err
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return "", nil, errors.New("Choose a bundle folder or manifest.json file.")
	}
	root := resolved
	if !info.IsDir() {
		if strings.ToLower(filepath.Base(resolved)) != "manifest.json" {
			return "", nil, errors.New("Choose a bundle folder or manifest.json file.")
		}
		root = filepath.Dir(resolved)
	}
	manifest, err := runner.LoadManifestFromRoot(root)
	if err != nil {
		return "", nil, err
	}
	return root, manifest, nil
}

func (s *Server) handleStateSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		BundleGeneration *int64         `json:"bundleGeneration"`
		State            map[string]any `json:"state"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.BundleGeneration == nil || *body.BundleGeneration < 0 {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected non-negative bundleGeneration.", Code: "usage"}, false)
		return
	}
	if body.State == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected state object.", Code: "usage"}, false)
		return
	}

	s.bundleMu.RLock()
	curGen := s.bundleGeneration
	changing := s.setupContextChanging
	bundleRoot := s.bundleRoot
	s.bundleMu.RUnlock()
	if bundleRoot == "" {
		bundleRoot = s.cfg.BundleRoot
	}
	if changing || *body.BundleGeneration != curGen {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}, false)
		return
	}
	if bundleRoot == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Bundle root is not configured.", Code: "bundle_unavailable"}, false)
		return
	}

	updated, err := s.saveBundleStatePatch(bundleRoot, body.State, func() error {
		s.bundleMu.RLock()
		defer s.bundleMu.RUnlock()
		if s.bundleGeneration != *body.BundleGeneration || (s.bundleRoot != "" && s.bundleRoot != bundleRoot) {
			return &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}
		}
		return nil
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}
	writeJSON(w, http.StatusOK, updated)
}

func defaultBundleState() map[string]any {
	return map[string]any{
		"localizationCode":        nil,
		"configFilePaths":         map[string]any{},
		"fieldValues":             map[string]any{},
		"autoFilledFieldIDs":      []any{},
		"checkedOptions":          map[string]any{},
		"selectedPageID":          nil,
		"sectionExpansion":        map[string]any{},
		"setupRun":                nil,
		"jobHistory":              []any{},
		"dismissedJobIDs":         []any{},
		"iconSet":                 "platform",
		"colorTheme":              "system",
		"useNamesInLinks":         true,
		"healthTasksAcknowledged": false,
		"webUIFont":               "system",
		"uiMode":                  "basic",
	}
}

func (s *Server) readBundleState(bundleRoot string) map[string]any {
	base := defaultBundleState()
	if bundleRoot == "" {
		return base
	}
	raw, err := os.ReadFile(filepath.Join(bundleRoot, bundleStateFileName))
	if err != nil {
		return base
	}
	var parsed map[string]any
	if err := json.Unmarshal(raw, &parsed); err != nil || parsed == nil {
		return base
	}
	for k, v := range parsed {
		base[k] = v
	}
	return base
}

func (s *Server) saveBundleStatePatch(bundleRoot string, patch map[string]any, verify func() error) (map[string]any, error) {
	statePath := filepath.Join(bundleRoot, bundleStateFileName)
	var result map[string]any
	err := auth.WithSettingsFileLock(statePath, func(target string) error {
		if verify != nil {
			if err := verify(); err != nil {
				return err
			}
		}
		current := s.readBundleState(bundleRoot)
		for k, v := range patch {
			current[k] = v
		}
		encoded, err := json.MarshalIndent(current, "", "  ")
		if err != nil {
			return err
		}
		if err := writeFileAtomic(target, append(encoded, '\n'), 0o600); err != nil {
			return err
		}
		result = current
		return nil
	})
	return result, err
}

func (s *Server) handleConfigLoad(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		ControlID string `json:"controlID"`
		Path      string `json:"path"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.ControlID == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected controlID.", Code: "usage"}, false)
		return
	}
	bundleRoot, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	ctrl, err := runner.FindConfigEditorControl(manifest, body.ControlID)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	target, herr := resolveClassicConfigPath(ctrl, body.Path, bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	doc, err := readConfigTOMLDoc(target)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read config file.", Code: "config_read_failed"}, false)
		return
	}
	values := make(map[string]any, len(ctrl.Settings))
	for _, setting := range ctrl.Settings {
		key := setting.Key
		if key == "" {
			key = setting.ID
		}
		if val, exists := doc[key]; exists {
			values[key] = val
		} else if setting.Value != nil {
			values[key] = setting.Value
		} else {
			values[key] = ""
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"path":     target,
		"values":   values,
		"warnings": []string{},
	})
}

func (s *Server) handleConfigSave(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	var body struct {
		ControlID string         `json:"controlID"`
		Path      string         `json:"path"`
		Values    map[string]any `json:"values"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if body.ControlID == "" || body.Values == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Expected controlID and values.", Code: "usage"}, false)
		return
	}
	bundleRoot, manifest, _, herr := s.snapshotBundleForRequest()
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	ctrl, err := runner.FindConfigEditorControl(manifest, body.ControlID)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}
	target, herr := resolveClassicConfigPath(ctrl, body.Path, bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	updates := make(map[string]any)
	for _, setting := range ctrl.Settings {
		key := setting.Key
		if key == "" {
			key = setting.ID
		}
		var val any
		var found bool
		for _, candidate := range []string{key, setting.ID, ctrl.ID + "." + setting.ID} {
			if v, ok := body.Values[candidate]; ok {
				val = v
				found = true
				break
			}
		}
		if !found {
			continue
		}
		if setting.Kind == "path" {
			if sv, ok := val.(string); ok {
				val = runner.ExpandPathTokens(sv, bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir, target)
			}
		}
		updates[key] = val
	}

	err = auth.WithSettingsFileLock(target, func(lockedTarget string) error {
		doc, rerr := readConfigTOMLDoc(lockedTarget)
		if rerr != nil {
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Refusing to update malformed config file.", Code: "config_read_failed"}
		}
		if _, ok := updates["mygenomes_library"]; ok {
			delete(doc, "dataset_library")
			delete(doc, "genome_library")
		}
		for k, v := range updates {
			doc[k] = v
		}
		return writeConfigTOMLDocAtomically(lockedTarget, doc)
	})
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}

	writeJSON(w, http.StatusOK, map[string]any{
		"path":   target,
		"values": updates,
	})
}

func resolveClassicConfigPath(ctrl *runner.ControlSpec, requestedPath, bundleRoot, usersWorkspace, appSupport string) (string, *auth.HTTPError) {
	if ctrl == nil || ctrl.ConfigFile == nil || strings.TrimSpace(ctrl.ConfigFile.Path) == "" {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Settings editor has no configFile.", Code: "usage"}
	}
	declaredExpanded := runner.ExpandPathTokens(ctrl.ConfigFile.Path, bundleRoot, usersWorkspace, appSupport, "")
	if !filepath.IsAbs(declaredExpanded) {
		declaredExpanded = filepath.Join(bundleRoot, declaredExpanded)
	}
	if strings.TrimSpace(requestedPath) == "" {
		return filepath.Clean(declaredExpanded), nil
	}
	reqExpanded := runner.ExpandPathTokens(requestedPath, bundleRoot, usersWorkspace, appSupport, "")
	if !filepath.IsAbs(reqExpanded) {
		reqExpanded = filepath.Join(bundleRoot, reqExpanded)
	}
	// Preserve Node's safety guard: requested config file must share the declared file extension.
	declaredExt := strings.ToLower(filepath.Ext(declaredExpanded))
	reqExt := strings.ToLower(filepath.Ext(reqExpanded))
	if declaredExt != "" && reqExt != declaredExt {
		return "", &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: fmt.Sprintf("Settings file must use the %s extension.", declaredExt),
			Code:    "forbidden",
		}
	}
	return filepath.Clean(reqExpanded), nil
}
